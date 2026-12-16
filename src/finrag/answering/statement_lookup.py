"""Read an exact annual consolidated statement line from already cited source blocks."""

import re
from datetime import datetime
from decimal import InvalidOperation

from finrag.agent.scope import explicit_fiscal_years
from finrag.answering.calculations import numeric
from finrag.answering.segment_margin import YEAR_HEADER, row_amounts
from finrag.core.models import Block

TITLE = re.compile(r"consolidated statements? of (?:operations|income|earnings)", re.IGNORECASE)
STATEMENT_TITLES = tuple(
    f"consolidated statement{plural} of {name}"
    for plural in ("", "s") for name in ("operations", "income", "earnings")
)
PRIOR_SCOPE = re.compile(
    r"(?:公司(?:整体|合并)(?:口径|总额)?|合并报表)(?:[（(]非分部[）)])?"
    r"|(?:company-wide|(?:company )?consolidated(?: total)?)", re.IGNORECASE,
)
METRICS = {
    "经营利润": ("合并经营利润", ("operating income", "operating income (loss)", "operating profit", "income from operations")),
    "营业利润": ("合并经营利润", ("operating income", "operating income (loss)", "operating profit", "income from operations")),
    "总收入": ("合并总收入", (
        "net revenue", "total net revenue", "revenue", "revenues", "total revenue", "net sales", "total net sales",
    )),
    "毛利润": ("合并毛利润", ("gross profit",)),
    "净利润": ("合并净利润", ("net income", "net income (loss)")),
}
QUESTION = re.compile(
    r"(?:那[，,\s]*)?(?:FY\s*(?:20\d{2}|\d{2})\s*)?(?:按)?(?:公司)?合并(?:口径\s*)?"
    r"(?P<metric>经营利润|营业利润|总收入|毛利润|净利润)(?:呢|是多少|多少)?[？?。]?", re.IGNORECASE,
)
SCALES = {"thousands": "千", "millions": "百万", "billions": "十亿"}
UNITS = re.compile(
    r"\(in (thousands|millions|billions)(?: of ((?:U\.S\. )?dollars|USD))?"
    r"(?:, except (?:for )?per share (?:amounts|data))?\)", re.IGNORECASE,
)
SHARED_YEAR_END = re.compile(
    r"(?:for the )?years?\s+ended\s+(?P<month>[A-Za-z]{3,9})\s+(?P<day>[0-9]{1,2}),?",
    re.IGNORECASE,
)
MONEY_ANCHORS = set().union(*(labels for _, labels in METRICS.values()))


def requested_consolidated_line(question):
    match = QUESTION.fullmatch(question.strip())
    if match:
        return METRICS[match["metric"]]
    return None


def lookup_year(request, context):
    focus = context.latest_focus
    if (
        not focus or len(focus.tickers) != 1 or len(focus.fact_years) != 1
        or not PRIOR_SCOPE.fullmatch(focus.business_scope or "")
        or context.comparison_status != "inactive" or context.pending_clarification
    ):
        return None
    year = focus.fact_years[0]
    stated = explicit_fiscal_years(request.question)
    return year if not stated or stated == {year} else None


def column_date(cell):
    for standard in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(cell.strip(), standard).date()
        except ValueError:
            continue
    return None


def statement_periods(heading, inline, following):
    cells = inline or following
    shared = SHARED_YEAR_END.fullmatch(heading.strip())
    if shared and all(re.fullmatch(r"20[0-9]{2}", cell) for cell in cells):
        return [column_date(f'{shared["month"]} {shared["day"]}, {cell}') for cell in cells]
    return [column_date(cell) for cell in cells]


def statement_series(text, period_end, labels, *, unit_note=None):
    rows = [line.split("|") for line in text.splitlines()]
    headings = [i for i, row in enumerate(rows) if YEAR_HEADER.search(" ".join(row))]
    if len(headings) != 1 or headings[0] + 1 >= len(rows):
        return None
    header = headings[0]
    label = next((i for i, cell in enumerate(rows[header]) if YEAR_HEADER.search(cell)), None)
    if label is None:
        return None
    inline = [cell.strip() for cell in rows[header][label + 1 :] if cell.strip()]
    following = [cell.strip() for cell in rows[header + 1] if cell.strip()]
    periods = statement_periods(rows[header][label], inline, following)
    current = column_date(period_end)
    if not current or not periods or None in periods or len(set(periods)) != len(periods) or current != max(periods):
        return None
    start = header + (1 if inline else 2)
    inline_unit = UNITS.fullmatch(" ".join(cell.strip() for cell in rows[start] if cell.strip())) if start < len(rows) else None
    separate_unit = UNITS.fullmatch(unit_note.strip()) if unit_note else None
    if inline_unit and separate_unit:
        inline_basis = tuple((part or "").casefold() for part in inline_unit.groups())
        separate_basis = tuple((part or "").casefold() for part in separate_unit.groups())
        if inline_basis != separate_basis:
            return None
    scale = inline_unit or separate_unit
    body = rows[start + bool(inline_unit) :]
    candidates = [row for row in body if row[0].strip().casefold() in labels]
    if not scale or len(candidates) != 1:
        return None
    row = candidates[0]
    amounts = row_amounts(row, len(periods))
    if amounts is None:
        return None
    named_usd = (scale[2] or "").casefold() in {"usd", "u.s. dollars"}
    monetary_rows = MONEY_ANCHORS.union(labels)
    printed_dollar = any(
        cell.strip() == "$"
        for r in body
        if r[0].strip().casefold() in monetary_rows
        for cell in r[1:]
    )
    if not (named_usd or printed_dollar) or (scale[2] and not named_usd):
        return None
    try:
        values = {period: numeric(amount) for period, amount in zip(periods, amounts, strict=True)}
    except (ValueError, InvalidOperation):
        return None
    return values, SCALES[scale[1].lower()], named_usd, "|".join(row)


def table_value(text, period_end, labels, *, unit_note=None):
    if series := statement_series(text, period_end, labels, unit_note=unit_note):
        values, scale, named_usd, row = series
        return values[max(values)], scale, named_usd, row
    return None


def titled_statement_values(blocks, filing, labels):
    book = {b.ordinal: b for b in blocks
            if b.document_id == filing.id and b.section in {"Item 8", "Item 15", "Cover"}}
    for ordinal, title in book.items():
        if title.kind not in {"text", "heading"} or not TITLE.fullmatch(title.text.strip()):
            continue
        first = book.get(ordinal + 1)
        if not first:
            continue
        unit = (
            first if first.kind in {"text", "heading"} and first.section == title.section
            and UNITS.fullmatch(first.text.strip()) else None
        )
        table = book.get(ordinal + 2) if unit else first
        if not table or table.kind != "table" or table.section != title.section:
            continue
        if title.section == "Cover":
            row_names = {line.split("|", 1)[0].strip().casefold() for line in table.text.splitlines()}
            if filing.form != "10-K" or unit is None or not all(
                row_names.intersection(METRICS[metric][1]) for metric in ("总收入", "经营利润", "净利润")
            ):
                continue
        if values := table_value(table.text, filing.period_end, labels, unit_note=unit.text if unit else None):
            yield [title, unit, table] if unit else [title, table], values


def lookup_consolidated_line(evidence, catalog, read_blocks, *, ticker, year, labels):
    eligible = []
    for citation, item in evidence.items():
        filing = catalog.by_id.get(item["document_id"])
        if filing and filing.ticker == ticker and filing.fiscal_year == year:
            if filing.form != "10-K":
                return None
            eligible.append((citation, item, filing))
    ids = sorted({span["block_id"] for _, item, _ in eligible for span in item["source_spans"]})
    if not ids or len(ids) > 128:
        return None
    blocks = {row["payload"]["id"]: Block.model_validate(row["payload"]) for row in read_blocks(ids)}
    found = []
    for citation, item, filing in eligible:
        complete = []
        for span in item["source_spans"]:
            block = blocks.get(span["block_id"])
            if (block and block.document_id == filing.id and block.start == span["start"]
                and block.end == span["end"] and block.text in item["text"]):
                complete.append(block)
        for parts, value in titled_statement_values(complete, filing, labels):
            found.append((citation, filing, parts[0].text, *value))
    if not found or len({(filing.id, amount, scale, usd) for _, filing, _, amount, scale, usd, _ in found}) != 1:
        return None
    return found[0]


def render_consolidated_line(result, metric):
    citation, filing, title, amount, scale, named_usd, row = result
    unit = f"{scale}美元" if named_usd else f"{scale}（原表以 $ 列示）"
    text = f"{filing.ticker} FY{filing.fiscal_year}（截至 {filing.period_end}）{metric}为 **{amount:,f} {unit}**[{citation}]。"
    return {
        "answer": text, "prompt_version": "published-consolidated-statement-v1", "model_called": False,
        "structured_answer": {"sections": [{
            "need_id": "n1", "status": "supported", "answer": text,
            "citations": [citation], "missing_evidence": [],
        }], "limitations": []},
        "source_value": {"amount": str(amount), "unit": unit, "title": title, "row": row},
        "structural_validation": "verified original statement, metric row, period column and printed unit",
        "source": "src/finrag/answering/statement_lookup.py",
    }
