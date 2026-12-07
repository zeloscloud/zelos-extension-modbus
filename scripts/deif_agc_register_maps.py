#!/usr/bin/env python3
"""Build register maps for DEIF AGC genset controllers from DEIF's Modbus tables.

Source: the "Modbus server tables" workbook of the AGC 150 and the "Modbus tables"
workbook of the AGC-4 Mk II (https://www.deif.com/documentation/), sheet
`Input register (04)`. Both share the layout this script reads.

What the workbook and the AGC 150 Modbus server manual (4189341435) settle:

- `Modbus address` is the address on the wire: the `PLC address` column beside it
  is that number + 300001. `address_base` is 0, function 04 (input registers).
- `AB` is one register; `ABCD` is two, "HI16 on lowest address".
- "Actual value = Value in register * 10^-Scaling".
- A row with a `Bit` is one bit of the register at that address. Bit 0 is taken as
  the least significant; DEIF does not say.

What is kept (a commissioning view of a genset controller, read-only):

- Rows marked for the `GEN` controller type only: the other types reuse the same
  addresses for other signals.
- The address ranges in `KEEP`, by function group, without the rows `LEAVE_OUT`
  matches (day/week/month counters, user-assigned inputs).
- Addresses 0-499 are a user-configurable copy area and are not mapped.
- A unit that follows a controller setting (`Deg C/F`, `bar/psi`) is not claimed.

Events are the workbook's function groups. A field is the controller function
name with `<` and `>` spelled `lt` and `gt` (`G U> 1` and `G U< 1` would
otherwise collide) and other characters outside `[A-Za-z0-9_-]` replaced by `_`.

Usage:
    uv run --with openpyxl python scripts/deif_agc_register_maps.py \\
        agc-150-modbus-server-tables-4189341212-uk.xlsx \\
        agc-4-mk-ii-modbus-tables-4189341272-uk.xlsx zelos_extension_modbus/maps/deif
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import openpyxl

#: Workbook title -> (file stem, device, source title, URL).
DEVICES = {
    "AGC 150 Modbus descriptions": (
        "agc_150",
        "DEIF AGC 150 genset controller (GEN), Modbus RTU/TCP",
        "AGC 150 Modbus server tables 4189341212",
        "https://deif-cdn-umbraco.azureedge.net/media/f2hiadel/"
        "agc-150-modbus-server-tables-4189341212-uk.xlsx",
    ),
    "AGC-4 Mk II Modbus descriptions": (
        "agc_4_mk_ii",
        "DEIF AGC-4 Mk II genset controller (GEN), Modbus RTU (options H2 and H9)",
        "AGC-4 Mk II Modbus tables 4189341272",
        "https://deif-cdn-umbraco.azureedge.net/media/u2blk5ge/"
        "agc-4-mk-ii-modbus-tables-4189341272-uk.xlsx",
    ),
}
#: (function group, first address, last address) kept.
KEEP = [
    ("APPL version", 500, 500),
    ("AC measurement", 501, 527),  # generator U, f, angle, I, P, Q, S
    ("Counter", 528, 537),  # generator export energy
    ("AC measurement", 538, 547),  # generator PF, busbar U and f
    ("Counter", 554, 566),  # running hours, alarm counts, breaker operations, starts
    ("DC measurement", 567, 567),  # DC supply
    ("AC measurement", 573, 574),  # cos phi
    ("DC measurement", 576, 576),  # RPM
    ("EIC measurement", 593, 598),  # engine speed, coolant, oil, fuel
    ("EIC measurement", 601, 602),  # coolant level, fuel rate
    ("EIC measurement", 608, 608),  # load at current speed
    ("EIC measurement", 610, 610),  # exhaust gas temperature
    ("EIC measurement", 613, 613),  # keyswitch battery potential
    ("Counter", 770, 775),  # controller name
    ("Counter", 796, 805),  # generator import energy
    ("EIC measurement", 909, 910),  # engine hours
    ("AC alarm", 1000, 1005),
    ("Alarm", 1005, 1006),  # synchronising, breaker and regulation failures
    ("Alarm", 1010, 1010),  # emergency stop
    ("Alarm", 1013, 1015),  # speed, start/stop, supply, service
    ("Relay state", 1017, 1017),  # run coil, start prepare, start, stop coil
    ("Plant logic state", 1018, 1018),
    ("Modes", 1018, 1019),
    ("Plant logic state", 1050, 1050),
]
LEAVE_OUT = re.compile(
    r", (day|week|month)$|shutdown override|^Multi input|^W\. fail|^Digital alarm input (?!4 \()"
    r"|analogue LS instead of PMS|^Relay +\d+$"
)
#: `Cos-phi Inductive/Capacitive 0=Inductive, 1=Capacitive`: a name and its value labels.
LABELS = re.compile(r"^(.+?) ((?:\d+ ?= ?[A-Za-z ]+)(?:, \d+ ?= ?[A-Za-z ]+)+)$")
TYPES = {
    "INT16s": ("int16", "AB"),
    "INT16u": ("uint16", "AB"),
    "INT32s": ("int32", "ABCD"),
    "INT32u": ("uint32", "ABCD"),
}
UNITS = {
    "kVAr": "kvar",
    "kVArh": "kvarh",
    "perc": "%",
    "Deg": "°",
    "RPM": "rpm",
    "PF": "",
    "cosPhi": "",
    "none": "",
    "None": "",
}
#: Units that follow a controller setting: the value is kept, no unit is claimed.
BY_SETTING = {"Deg C/F", "bar/psi", "degC/degF", "C/F", "deg C/F"}
UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")
NAME_LETTERS = re.compile(r"^Controller name letter \d+ \+ \d+\.")


def safe(text: str) -> str:
    """A name the trace layer keeps as is; `<` and `>` survive as `lt` and `gt`."""
    return UNSAFE.sub("_", text.replace("<", " lt ").replace(">", " gt ")).strip("_")


def _rows(path: Path) -> tuple[str, str, list[dict[str, Any]]]:
    """(workbook title, software version line, GEN rows of the input register sheet)."""
    book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    about = [r[0] for r in book["Descriptions"].iter_rows(max_row=5, values_only=True)]
    rows = list(book["Input register (04)"].iter_rows(values_only=True))
    top = next(i for i, r in enumerate(rows) if r and r[0] == "Function group")
    header = [str(c).strip() if c else "" for c in rows[top]]
    out = []
    for cells in rows[top + 1 :]:
        row = dict(zip(header, cells, strict=False))
        if row["Modbus address"] is not None and row["GEN"] == "X":
            plc = row["PLC address"]
            if plc not in (None, "") and int(plc) != 300001 + int(row["Modbus address"]):
                raise ValueError(f"{row['Modbus address']}: PLC address is not address + 300001")
            out.append(row)
    return str(about[0]), str(about[3]), out


def _kept(row: dict[str, Any]) -> bool:
    address, group = int(row["Modbus address"]), row["Function group"]
    name = str(row["Controller function name"]).strip()
    listed = any(g == group and lo <= address <= hi for g, lo, hi in KEEP)
    return listed and not LEAVE_OUT.search(name)


def _register(row: dict[str, Any]) -> dict[str, Any]:
    address = int(row["Modbus address"])
    text = " ".join(str(row["Controller function name"]).split())
    reg: dict[str, Any] = {"name": safe(text), "type": "input", "address": address}
    note = text
    if row["Channel"] not in (None, ""):
        note += f". Channel {row['Channel']}"
    if row["Data type"] == "BOOL":
        if row["Bit"] in (None, "") or not 0 <= int(row["Bit"]) <= 15:
            raise ValueError(f"{address} {text!r}: BOOL without a bit")
        return reg | {"bit": int(row["Bit"]), "description": note}
    if row["Data type"] not in TYPES or row["Bit"] not in (None, ""):
        raise ValueError(f"{address} {text!r}: unknown data type {row['Data type']!r}")
    datatype, layout = TYPES[row["Data type"]]
    if row["Data format"] != layout:
        raise ValueError(f"{address} {text!r}: {datatype} with format {row['Data format']!r}")
    reg["datatype"] = datatype
    if labels := LABELS.match(text):
        reg["name"] = safe(labels[1])
        reg["values"] = {
            k.strip(): v.strip() for k, v in (pair.split("=") for pair in labels[2].split(","))
        }
    scaling = row["Scaling (10⁻ˣ)"]
    if scaling not in (0, 1, 2, 3):
        raise ValueError(f"{address} {text!r}: unknown scaling {scaling!r}")
    if scaling:
        reg["scale"] = 1 / 10**scaling
    unit = str(row["Unit"] or "").strip()
    if unit in BY_SETTING:
        note += f". Unit {unit}, by controller setting"
    elif unit := UNITS.get(unit, unit):
        if not re.fullmatch(r"[A-Za-z%°/]+", unit):
            raise ValueError(f"{address} {text!r}: unknown unit {unit!r}")
        reg["unit"] = unit
    return reg | {"description": note}


def build(path: Path) -> tuple[str, dict[str, Any]]:
    """(file stem, map) for one workbook."""
    title, version, rows = _rows(path)
    stem, device, source, url = DEVICES[title]
    events: dict[str, list[dict[str, Any]]] = {}
    letters: list[dict[str, Any]] = []
    seen: set[tuple[int, Any]] = set()
    for row in filter(_kept, rows):
        key = (int(row["Modbus address"]), row["Bit"])
        if key in seen:
            raise ValueError(f"{key}: two GEN rows")
        seen.add(key)
        if NAME_LETTERS.match(str(row["Controller function name"])):
            letters.append(row)  # two ASCII characters per register: one string
            continue
        events.setdefault(safe(row["Function group"]), []).append(_register(row))
    if letters:
        first = int(letters[0]["Modbus address"])
        if [int(r["Modbus address"]) for r in letters] != list(range(first, first + len(letters))):
            raise ValueError("controller name registers are not contiguous")
        events[safe(letters[0]["Function group"])].append(
            {
                "name": "Controller_name",
                "type": "input",
                "address": first,
                "datatype": "string",
                "length": len(letters),
                "description": f"Controller name letter 1 to {2 * len(letters)}. "
                "Read as HEX and convert to ASCII.",
            }
        )
    for regs in events.values():
        regs.sort(key=lambda r: (r["address"], r.get("bit", -1)))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    revision = re.search(r"\(Revision (\w+)\).*software version ([\d.]+)", version)
    return stem, {
        "name": f"deif_{stem}",
        "description": f"{device}, input registers (function 04). Generated from "
        f"DEIF {source}, revision {revision[1]} (software version {revision[2]}): {url} "
        f"(sha256 {digest[:12]}). Read-only.",
        "device": {"address_base": 0},
        "events": events,
    }


def main() -> None:
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    out = Path(sys.argv[-1])
    out.mkdir(parents=True, exist_ok=True)
    for workbook in sys.argv[1:-1]:
        stem, doc = build(Path(workbook))
        target = out / f"{stem}.json"
        target.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        count = sum(len(e) for e in doc["events"].values())
        print(f"{target.name}: {len(doc['events'])} events, {count} registers")


if __name__ == "__main__":
    main()
