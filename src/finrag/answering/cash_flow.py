"""Read cash purchases and operating cash from dated consolidated statements."""

import re
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from itertools import pairwise

from finrag.answering.calculations import numeric
from finrag.answering.segment_margin import row_amounts, year_columns
from finrag.answering.statement_lookup import UNITS, column_date

TITLES = ("consolidated statements of cash flows", "consolidated statement of cash flows")
YEAR_HEADER = re.compile(r"(?:for the )?years? ended\b", re.IGNORECASE)
SECTIONS = re.compile(r"(?:cash flows? from )?(operating|investing|financing) activities")
NET_CASH = re.compile(
    r"net cash (?:provided by|from|used (?:in|for)|provided by \(used (?:in|for)\)) (operating|investing)"
    r" activities(?: of (continuing|discontinued) operations)?"
)
PPE = re.compile(
    r"(?:purchases of|purchases related to|payments for|additions to|expenditures for) "
    r"(?:property,? plant,? and equipment|property and equipment)"
    r"(?P<mixed> and intangible assets)?"
)


@dataclass(frozen=True)
class CashFlow:
    operating: Decimal
    spending: tuple[Decimal, ...]  # Positive outflows, ordered by operating scope.
    category: str
    split_spending: bool
    scale: str
    currency: str

    @property
    def value(self):
        return self.operating - sum(self.spending)


def read_amount(row, dates, slot):
    clean = ["0" if cell in {"—", "–", "-"} else cell for cell in row]
    if not (amounts := row_amounts(clean, len(dates))):
        return None
    try:
        return numeric(amounts[slot])
    except (ValueError, DecimalException):
        return None


def annual_cash_columns(rows, period_end):
    if len(rows) < 5:
        return None
    heading = list(filter(None, rows[0]))
    if not heading or not (prefix := YEAR_HEADER.match(heading[0])):
        return None
    columns = heading[1:] or list(filter(None, rows[1]))
    calendar = heading[0][prefix.end():].strip()
    if calendar:
        years = year_columns(columns)
        if not years:
            return None
        dates = [column_date(f"{calendar.rstrip(',')}, {year}") for year in years]
    else:
        dates = [column_date(c) for c in columns]
    latest = column_date(period_end)
    if not latest or not 2 <= len(dates) <= 4 or None in dates or len(set(dates)) != len(dates) or latest != max(dates):
        return None
    if not all(350 <= (a-b).days <= 380 for a, b in pairwise(sorted(dates, reverse=True))):
        return None
    slot = dates.index(latest)
    return dates, slot, 1 if heading[1:] else 2


def cash_flow_rows(table, period_end, unit_note=None):
    rows = [[c.strip() for c in line.split("|")] for line in table.splitlines()]
    if not (columns := annual_cash_columns(rows, period_end)):
        return None
    dates, slot, next_row = columns
    printed = UNITS.fullmatch(" ".join(filter(None, rows[next_row])))
    separate = UNITS.fullmatch(unit_note.strip()) if unit_note else None
    if not (units := printed or separate) or (printed and separate and printed.groups() != separate.groups()):
        return None
    currency = (units[2] or "").casefold()
    if not currency and not any("$" in r[1:] for r in rows[next_row:]):
        return None
    currency = "USD" if currency in {"u.s. dollars", "usd"} else (currency or "printed dollar")
    totals, spends = {}, []
    sections, section = [], None
    for i, row in enumerate(rows[next_row + bool(printed):]):
        label = re.sub(r"\s+", " ", row[0].casefold().rstrip(":")).strip()
        if kind := SECTIONS.fullmatch(label):
            section = kind[1]
            sections.append(section)
        if section not in {"operating", "investing"}:
            continue
        if total := NET_CASH.fullmatch(label):
            key = (total[1], total[2] or "total")
            if total[1] != section or key in totals or (val := read_amount(row, dates, slot)) is None:
                return None
            totals[key] = i, val
        if section == "investing" and (purchase := PPE.fullmatch(label)):
            val = read_amount(row, dates, slot)
            if val is None or val > 0:
                return None
            spends.append((i, -val, "combined" if purchase["mixed"] else "ppe"))
    if sections != ["operating", "investing", "financing"] or not spends:
        return None
    if not (op := totals.get(("operating", "total"))) or not (inv := totals.get(("investing", "total"))):
        return None
    op_parts = [totals.get(("operating", s)) for s in ("continuing", "discontinued")]
    inv_parts = [totals.get(("investing", s)) for s in ("continuing", "discontinued")]
    split = any(op_parts) or any(inv_parts)
    if split:
        if any(p is None for p in (*op_parts, *inv_parts)):
            return None
        for parts, total in ((op_parts, op), (inv_parts, inv)):
            if not parts[0][0] < parts[1][0] < total[0] or sum(p[1] for p in parts) != total[1]:
                return None
        c, d = (x[0] for x in inv_parts)
        if len(spends) != 2 or not spends[0][0] < c < spends[1][0] < d:
            return None
    elif len(spends) != 1 or spends[0][0] >= inv[0]:
        return None
    if len({s[2] for s in spends}) != 1:
        return None
    return CashFlow(op[1], tuple(s[1] for s in spends), spends[0][2], split, units[1].casefold(), currency)


def filed_cash_flow(blocks, filing):
    local = {b.ordinal: b for b in blocks if b.document_id == filing.id and b.section in {"Item 8", "Item 15"}}
    candidates = []
    for number, title in local.items():
        if title.kind not in {"text", "heading"} or title.text.strip().casefold() not in TITLES:
            continue
        unit = local.get(number+1)
        if not unit or unit.section != title.section:
            continue
        separate = unit.kind in {"text", "heading"} and UNITS.fullmatch(unit.text.strip())
        table = local.get(number+2) if separate else unit
        if not table or table.kind != "table" or table.section != title.section:
            continue
        if data := cash_flow_rows(table.text, filing.period_end, unit.text if separate else None):
            candidates.append((data, [title, unit, table] if separate else [title, table]))
    if not candidates or len({data for data, _ in candidates}) != 1:
        return None
    return candidates[0]
