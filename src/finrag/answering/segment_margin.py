"""Compute a labeled comparable margin from complete, matching segment-table rows."""

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from finrag.answering.calculations import Worksheet, execute_worksheet, numeric
from finrag.core.models import Block

YEAR_HEADER = re.compile(r"\byears?\s+ended\b", re.IGNORECASE)
AMOUNT = re.compile(r"(?:[+−-]?\s*[\d,]+(?:\.\d+)?|\(\s*[\d,]+(?:\.\d+)?\s*\))")
ROWS = {
    "net sales": "sales",
    "net revenue": "sales",
    "operating income": "op",
    "operating income (loss)": "op",
    "operating profit": "op",
}
METRIC_GROUPS = {
    "revenues": "sales",
    "revenue": "sales",
    "net sales": "sales",
    **{label: metric for label, metric in ROWS.items()},
}
PRESENTATION = "same-segment-operating-margin-v1"


def year_columns(cells):
    columns = [cell.strip() for cell in cells if cell.strip()]
    if (
        2 <= len(columns) <= 4
        and all(re.fullmatch(r"(?:19|20)\d{2}", value) for value in columns)
        and len(set(columns)) == len(columns)
    ):
        return tuple(map(int, columns))
    return ()


def row_amounts(cells, width):
    amounts = [part.strip() for part in cells[1:] if part.strip() not in {"", "$"}]
    return amounts if len(amounts) == width and all(AMOUNT.fullmatch(n) for n in amounts) else None


def table_operands(text, label, years):
    """A named section followed by equally wide rows and a year header."""
    column_years, heading = (), False
    rows = [line.split("|") for line in text.splitlines()]
    for i, cells in enumerate(rows):
        name = cells[0].strip().casefold()
        if YEAR_HEADER.search(" ".join(cells)):
            heading, column_years = True, ()
            continue
        if heading:
            heading = False
            column_years = year_columns(cells)
            continue
        if name != label.casefold() or not set(years) <= set(column_years):
            continue
        operands = {}
        valid = True
        for child in rows[i + 1 : i + 6]:
            q = child[0].strip().casefold()
            if not q:
                break
            if q in {"gross margin", "gross profit", "net income", "net margin"}:
                valid = False
                break
            key = ROWS.get(q)
            if key is None:
                if q in {"operating expenses", "cost of sales"}:
                    continue
                break
            numbers = row_amounts(child, len(column_years))
            if key in operands or numbers is None:
                valid = False
                break
            operands[key] = (numbers, " | ".join(child))
        if valid and set(operands) == {"sales", "op"}:
            yield {
                key: {year: (values[column_years.index(year)], quote) for year in years}
                for key, (values, quote) in operands.items()
            }


def metric_group_operands(text, label, years):
    """One year header and one named segment row in each of two metric groups."""
    rows = [line.split("|") for line in text.splitlines()]
    headers = [i for i, row in enumerate(rows) if YEAR_HEADER.search(" ".join(row))]
    if len(headers) != 1 or headers[0] + 1 >= len(rows):
        return None
    after_header = headers[0] + 1
    columns = year_columns(rows[after_header])
    if not set(years) <= set(columns):
        return None
    metric, operands = None, {}
    for row in rows[after_header + 1 :]:
        name = row[0].strip().casefold()
        if name and not any(cell.strip() for cell in row[1:]):
            metric = METRIC_GROUPS.get(name.rstrip(":"))
        elif name == label.casefold() and metric:
            amounts = row_amounts(row, len(columns))
            if metric in operands or amounts is None:
                return None
            quote = "|".join(row)
            operands[metric] = {year: (amounts[columns.index(year)], quote) for year in years}
    return operands if set(operands) == {"sales", "op"} else None


def verified_segment_margin(data, read_blocks):
    binding = data.get("segment_margin_reference")
    if not binding or len(data["plan"]["needs"]) != 1:
        return None
    intent = data["conversation_resolution"]["intent"]
    if len(intent["fact_years"]) != 2:
        return None
    current, prior = sorted(intent["fact_years"], reverse=True)
    years = current, prior
    scoped = [
        e
        for e in data["runtime_evidence"]
        if e.get("ticker") in intent["tickers"]
        and e.get("filed_at", "9999") <= data["plan"]["as_of"]
        and e.get("fiscal_year") == current
        and binding.casefold() in e["text"].casefold()
    ]
    ids = sorted({span["block_id"] for e in scoped for span in e["source_spans"]})
    if not ids or len(ids) > 128:
        return None
    source = (Block.model_validate(row["payload"]) for row in read_blocks(ids))
    tables = {b.id: b for b in source if b.kind == "table"}
    matches = []
    for evidence in scoped:
        for span in evidence["source_spans"]:
            block = tables.get(span["block_id"])
            if (
                not block
                or block.document_id != evidence["document_id"]
                or block.start != span["start"]
                or block.end != span["end"]
                or block.text not in evidence["text"]
            ):
                continue
            candidates = list(table_operands(block.text, binding, years))
            if grouped := metric_group_operands(block.text, binding, years):
                candidates.append(grouped)
            for operands in candidates:
                try:
                    numbers = tuple(
                        numeric(operands[key][y][0]) for key in ("sales", "op") for y in years
                    )
                except (ValueError, InvalidOperation):
                    continue
                if min(numbers[:2]) > 0:
                    matches.append((evidence["citation"], operands, numbers))
    if not matches or len({match[2] for match in matches}) != 1:
        return None
    citation, operands, numbers = matches[0]
    values = []
    for key in ("sales", "op"):
        for year in years:
            raw, quote = operands[key][year]
            values.append(
                {
                    "id": f"{key}_{year}",
                    "value": str(numeric(raw)),
                    "citation": citation,
                    "quote": quote,
                    "unit": "same_table_monetary_units",
                    "label": f"{binding} {key}, FY{year}",
                }
            )
    metrics = [
        {
            "id": f"m_{y}",
            "label": f"FY{y} operating margin",
            "expression": f"op_{y}/sales_{y}*100",
            "unit": "percent",
        }
        for y in years
    ]
    metrics.append(
        {
            "id": "change",
            "label": "Operating margin change",
            "expression": f"m_{current}-m_{prior}",
            "unit": "percentage_points",
        }
    )
    audit = execute_worksheet(
        Worksheet(values=values, calculations=metrics), data["runtime_evidence"]
    )
    if audit["rejected"] or len(audit["results"]) != 3:
        return None
    current_rate, prior_rate, change = (
        Decimal(result["value"]).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        for result in audit["results"]
    )
    if change == 0:
        direction, movement = "基本持平。", "两年按两位小数计变动约 0.00 个百分点"
    elif change > 0:
        direction, movement = "上升。", f"增加 {abs(change):.2f} 个百分点"
    else:
        direction, movement = "下降。", f"减少 {abs(change):.2f} 个百分点"
    text = (
        f"{direction}按 {binding} 分部的经营利润 ÷ 分部收入，FY{prior} 为 "
        f"{prior_rate:.2f}%（{numbers[3]:,f} ÷ {numbers[1]:,f}），FY{current} 为 "
        f"{current_rate:.2f}%（{numbers[2]:,f} ÷ {numbers[0]:,f}），{movement}[{citation}]。"
    )
    if current_rate - prior_rate != change:
        text += "百分点变动按舍入前的利润率计算。"
    return {
        "answer": text,
        "prompt_version": PRESENTATION,
        "model_called": False,
        "structured_answer": {
            "sections": [
                {
                    "need_id": data["plan"]["needs"][0]["id"],
                    "status": "supported",
                    "answer": text,
                    "citations": [citation],
                    "missing_evidence": [],
                }
            ],
            "limitations": [],
        },
        "structural_validation": "verified input rows and exact Decimal arithmetic",
        "arithmetic_audit": audit,
        "source": "src/finrag/answering/segment_margin.py",
    }
