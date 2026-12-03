"""Calculate annual inventory days using dated consolidated financial statements."""

import re
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, DecimalException, localcontext
from itertools import pairwise

from finrag.answering.calculations import numeric
from finrag.answering.inventory_bridge import CONSOLIDATED
from finrag.answering.segment_margin import YEAR_HEADER, row_amounts
from finrag.answering.statement_lookup import SCALES, UNITS, column_date
from finrag.retrieval.context import complete_cited_blocks

VERSION = "verified-annual-inventory-days-v1"
REQUEST = re.compile(
    r"(?:(?:那|所以|那么)[，,\s]*)?(?:(?:就)?说明卖得更慢了[吗么]?[？?。]\s*)?"
    r"(?:按(?:库存|存货)?周转天数(?:再)?(?:看看|比较|算一下)|"
    r"(?:库存|存货)周转天数(?:是变长还是变短|是多少|怎么变|怎么算))"
    r"[？?。]?"
    r"|(?:and )?(?:compare|calculate|check) (?:the )?(?:annual )?"
    r"(?:inventory (?:turnover )?days|days inventory outstanding|DIO)[?.]?",
    re.IGNORECASE,
)
METRIC = re.compile(
    r"(?:库存|存货)周转天数|(?:inventory (?:turnover )?days|days inventory outstanding|DIO)",
    re.IGNORECASE,
)
OPENING_METRIC = re.compile(r"(?:期末(?:库存|存货)(?:余额)?|ending inventor(?:y|ies))", re.IGNORECASE)
BALANCE_TITLE = re.compile(r"consolidated (?:balance sheets?|statements? of financial position)", re.IGNORECASE)
OPERATING_TITLE = re.compile(
    r"consolidated statements? of (?:operations|income|earnings)(?: and comprehensive (?:income|loss))?",
    re.IGNORECASE,
)
BALANCE_UNITS = re.compile(
    r"\(in (thousands|millions|billions)(?: of ((?:u\.s\. )?dollars|usd))?, except par value amounts\)",
    re.IGNORECASE,
)
INVENTORY_LABELS = {"inventories", "inventory", "inventories, net", "inventory, net"}
COST_LABELS = {"cost of goods sold", "cost of sales"}
FISCAL_WEEKS = re.compile(
    r"\bfiscal(?: years?)?\s+(?P<years>20\d{2}(?:\s*,?\s*(?:and\s+)?20\d{2}){0,3})\s+"
    r"(?:each\s+)?(?:contained|consisted of|included|had)\s+(?P<weeks>5[23])\s*weeks",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class StatementPoint:
    year: int
    end: date
    amount: Decimal
    unit: tuple[str, str]
    citations: tuple[str, ...]
    report_year: int
    quote: str


def statement_points(block, title, units, filing, citations):
    balance = bool(BALANCE_TITLE.fullmatch(title.text.strip()))
    if not (balance or OPERATING_TITLE.fullmatch(title.text.strip())):
        return None
    table = [[cell.strip() for cell in line.split("|")] for line in block.text.splitlines()]
    if len(table) < 2:
        return None
    header = list(filter(None, table[0]))
    if not header:
        return None
    heading = header[0]
    if (balance and heading.casefold() != "as of") or (not balance and not YEAR_HEADER.search(heading)):
        return None
    printed_dates = header[1:]
    start = 1
    if not printed_dates:
        printed_dates = list(filter(None, table[1]))
        start = 2
    dates = [column_date(cell) for cell in printed_dates]
    closing = column_date(filing.period_end)
    if not closing or not 2 <= len(dates) <= 4 or None in dates or len(set(dates)) != len(dates):
        return None
    descending = sorted(dates, reverse=True)
    if descending[0] != closing or not all(350 <= (a-b).days <= 380 for a, b in pairwise(descending)):
        return None
    unit_text = units.text.strip()
    unit = UNITS.fullmatch(unit_text) or (BALANCE_UNITS.fullmatch(unit_text) if balance else None)
    dollar = any("$" in r[1:] for r in table[start:])
    if not unit or (not unit[2] and not dollar):
        return None
    unit_key = (unit[1].casefold(), (unit[2] or "printed dollar").casefold())
    if unit_key[1] in {"u.s. dollars", "usd"}:
        unit_key = (unit_key[0], "USD")
    labels = INVENTORY_LABELS if balance else COST_LABELS
    matched = [r for r in table[start:] if r[0].casefold() in labels]
    if len(matched) != 1 or not (amounts := row_amounts(matched[0], len(dates))):
        return None
    try:
        values = [numeric(value) for value in amounts]
    except (ValueError, DecimalException):
        return None
    if min(values) < 0 or (not balance and min(values) <= 0):
        return None
    quote = "|".join(matched[0])
    return "inventory" if balance else "cost", [
        StatementPoint(filing.fiscal_year - lag, end, values[dates.index(end)], unit_key,
                       citations, filing.fiscal_year, quote)
        for lag, end in enumerate(descending)
    ]


def select_operands(receipts, filings, years):
    grouped = {}
    for cite, blocks in receipts.items():
        for block in blocks.values():
            grouped.setdefault(block.document_id, {}).setdefault(block.ordinal, (cite, block))
    statements = {"inventory": {}, "cost": {}}
    weeks = {}
    for document, blocks in grouped.items():
        if not (filing := filings.get(document)):
            continue
        for ordinal, (cite, block) in blocks.items():
            if block.kind == "text" and block.section in {"Item 7", "Item 8", "Item 15"}:
                for note in FISCAL_WEEKS.finditer(block.text):
                    for year in map(int, re.findall(r"20\d{2}", note["years"])):
                        weeks.setdefault(year, {})[int(note["weeks"]) * 7] = cite
            if block.kind != "table" or block.section not in {"Item 8", "Item 15"}:
                continue
            title, unit = blocks.get(ordinal-2), blocks.get(ordinal-1)
            if not title or not unit or any(
                part.kind not in {"text", "heading"} or part.section != block.section
                for _, part in (title, unit)
            ):
                continue
            parts = tuple(dict.fromkeys((cite, title[0], unit[0])))
            if parsed := statement_points(block, title[1], unit[1], filing, parts):
                metric, points = parsed
                for point in points:
                    statements[metric].setdefault(point.year, []).append(point)
    needed = {"inventory": [years[0]-1, *years], "cost": years}
    picked = {}
    for metric, observed_years in needed.items():
        for year in observed_years:
            matches = statements[metric].get(year, ())
            if len({(p.end, p.amount, p.unit) for p in matches}) != 1:
                return None
            picked[metric, year] = max(matches, key=lambda p: p.report_year)
    if len({p.unit for p in picked.values()}) != 1:
        return None
    return picked, weeks


def calculate_inventory_days(picked, weeks, years):
    rows = []
    for year in years:
        opening, closing, cost = (
            picked["inventory", year-1], picked["inventory", year], picked["cost", year],
        )
        days = (closing.end - opening.end).days
        notes = weeks.get(year, {})
        if cost.end != closing.end or not 350 <= days <= 380 or (notes and set(notes) != {days}):
            return None
        with localcontext() as context:
            context.prec = 38
            result = (opening.amount + closing.amount) / 2 / cost.amount * days
        sources = list(dict.fromkeys((*opening.citations, *closing.citations, *cost.citations, *notes.values())))
        rows.append({
            "year": year, "opening_balance": str(opening.amount), "closing_balance": str(closing.amount),
            "cost_of_goods_sold": str(cost.amount), "previous_end": opening.end.isoformat(),
            "current_end": closing.end.isoformat(), "fiscal_days": days,
            "inventory_days": str(result), "unit": closing.unit[0], "currency": closing.unit[1],
            "citations": sources,
            "operands": {"opening": opening.quote, "closing": closing.quote, "cost": cost.quote},
        })
    return rows


def inventory_days(evidence, filings, read_blocks, years):
    if not (parts := select_operands(complete_cited_blocks(evidence, read_blocks), filings, years)):
        return None
    return calculate_inventory_days(*parts, years)


def verified_inventory_days(data, context, catalog, read_blocks):
    question = data["inputs"]["original_question"].strip()
    focus = context.latest_focus
    plan = data["plan"]
    intent = (data.get("conversation_resolution") or {}).get("intent") or {}
    tickers = intent.get("tickers") or []
    years = sorted(set(intent.get("fact_years") or []))
    if (
        not REQUEST.fullmatch(question) or not focus or len(tickers) != 1 or focus.tickers != tickers
        or len(years) != 2 or years[1] - years[0] != 1 or set(focus.fact_years) != set(years)
        or not OPENING_METRIC.fullmatch(focus.metric or "") or not METRIC.fullmatch(intent.get("metric") or "")
        or not CONSOLIDATED.fullmatch(focus.business_scope or "")
        or not CONSOLIDATED.fullmatch(intent.get("business_scope") or "")
        or context.latest_focus_turn_id not in intent.get("history_source_turn_ids", [])
        or context.pending_clarification or context.comparison_status != "inactive"
        or len(plan["needs"]) != 1 or [c["ticker"] for c in plan["companies"]] != tickers
    ):
        return None
    filings = {
        f.id: f for f in catalog.filings
        if f.ticker == tickers[0] and f.form == "10-K" and f.fiscal_year in years
        and f.fiscal_year in plan["companies"][0]["report_years"] and f.filed_at <= plan["as_of"]
    }
    if set(years) != {f.fiscal_year for f in filings.values()} or len(filings) != 2:
        return None
    evidence = [e for e in data["runtime_evidence"] if e["document_id"] in filings]
    if not (rows := inventory_days(evidence, filings, read_blocks, years)):
        return None
    return render_answer(plan["needs"][0]["id"], rows, tickers[0], bool(question.isascii()))


def render_answer(need_id, rows, ticker, english):
    display = [
        Decimal(row["inventory_days"]).quantize(Decimal(".01"), rounding=ROUND_HALF_UP) for row in rows
    ]
    first, last = display
    refs = list(dict.fromkeys(cite for row in rows for cite in row["citations"]))
    citation_text = "".join(f"[{cite}]" for cite in refs)
    if english:
        direction = "fell" if last < first else "rose" if last > first else "was unchanged at this precision"
        headline = (
            f"{ticker}'s estimated annual inventory days {direction} "
            f"(FY{rows[0]['year']} **{first} days**, FY{rows[1]['year']} **{last} days**) {citation_text}."
        )
        formula = "Inventory days = (opening inventory + closing inventory) / 2 / cost of goods sold × actual fiscal days."
    else:
        direction = "缩短" if last < first else "延长" if last > first else "按显示精度持平"
        headline = (
            f"{ticker} 的年度库存周转天数{direction}，"
            f"FY{rows[0]['year']} 约 **{first} 天**，FY{rows[1]['year']} 约 **{last} 天**{citation_text}。"
        )
        formula = "周转天数 =（期初库存 + 期末库存）÷ 2 ÷ 同期营业成本 × 财年实际天数。"
    details = []
    for row, value in zip(rows, display, strict=True):
        start, end, cost = (Decimal(row[k]) for k in ("opening_balance", "closing_balance", "cost_of_goods_sold"))
        cites = "".join(f"[{c}]" for c in row["citations"])
        details.append(
            f"- FY{row['year']}　({start:,f} + {end:,f}) ÷ 2 ÷ {cost:,f} × {row['fiscal_days']} ≈ {value}{cites}"
        )
    unit = rows[0]["unit"]
    limit = (
        f"Statement amounts share the same currency and scale ({unit}). Two closing balances approximate average inventory."
        if english else f"金额同为原报表货币的{SCALES[unit]}单位，两个年末余额的均值是平均库存的近似值。"
    )
    text = "\n\n".join((headline, formula, "\n".join(details), limit))
    return {
        "answer": text, "prompt_version": VERSION, "model_called": False,
        "structured_answer": {
            "sections": [{"need_id": need_id, "status": "supported", "answer": text,
                          "citations": refs, "missing_evidence": []}], "limitations": [],
        },
        "arithmetic_audit": {"version": VERSION, "rows": rows, "rejected": [],
                             "verification": "complete dated statements and consecutive actual fiscal year ends"},
        "source": "src/finrag/answering/inventory_days.py",
    }
