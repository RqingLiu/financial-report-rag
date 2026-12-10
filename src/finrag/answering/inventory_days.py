"""Calculate annual inventory days using dated consolidated financial statements."""

import re
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, DecimalException, localcontext
from itertools import pairwise
from typing import Literal

from pydantic import Field, field_validator

from finrag.agent.planner import ConfirmedContext, Contract, Request
from finrag.agent.scope import FACT_YEAR, alias_spans, explicit_fiscal_years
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
OPENING_METRIC = re.compile(r"(?:期末(?:库存|存货)(?:余额)?|(?:ending )?inventor(?:y|ies))", re.IGNORECASE)
DIRECT_METRIC = re.compile(
    r"(?:(?:那么|那|所以)[，,\s]*)?(?:请\s*)?(?:帮我\s*)?"
    r"(?:(?:查(?:一下)?|比较|对比|算一下|计算|给我|看一下)\s*)?"
    r"(?:(?:公司)?合并(?:口径)?\s*)?(?:的\s*)?(?:年度\s*)?(?:库存|存货)周转天数"
    r"(?:是多少|多少|呢|如何|怎么变|是变长还是变短)?\s*[？?。]?"
    r"|(?:(?:please )?(?:compare|calculate|check|show(?: me)?|what (?:is|are|was|were)) )?"
    r"(?:the )?(?:annual )?(?:inventory (?:turnover )?days|days inventory outstanding|DIO)[?.]?",
    re.IGNORECASE,
)
BALANCE_NAMES = ("balance sheet", "balance sheets", "statement of financial position", "statements of financial position")
OPERATING_NAMES = tuple(
    f"statement{plural} of {name}{suffix}"
    for plural in ("", "s") for name in ("operations", "income", "earnings")
    for suffix in ("", " and comprehensive income", " and comprehensive loss")
)
STATEMENT_WINDOWS = tuple(f"consolidated {name}" for name in (*BALANCE_NAMES, *OPERATING_NAMES))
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


class InventoryDaysCall(Contract):
    operation: Literal["inventory_days"] = "inventory_days"
    formula: Literal["average_inventory_cogs_actual_days_v1"] = "average_inventory_cogs_actual_days_v1"
    scope: Literal["consolidated"] = "consolidated"
    ticker: str = Field(pattern=r"^[A-Z0-9.-]{1,16}$")
    fact_years: tuple[int, ...] = Field(min_length=1, max_length=3)
    as_of: date
    history_source_turn_id: str | None = None

    @field_validator("fact_years")
    @classmethod
    def ordered_annual_years(cls, years):
        if not 1901 <= min(years) <= max(years) <= 9999 or any(
            after - before != 1 for before, after in pairwise(years)
        ):
            raise ValueError("inventory_days_requires_consecutive_annual_periods")
        return years


def inventory_days_requested(question):
    return METRIC.search(question) or REQUEST.fullmatch(question.strip())


def bind_inventory_days(request, context, catalog):
    """Bind the user objective independently of model-created evidence needs."""
    question = request.question.strip()
    if len(question) > 1600 or not inventory_days_requested(question) or request.reading_context.strip() or (
        context and (context.pending_clarification or context.comparison_status != "inactive")
    ):
        return None
    scope = ConfirmedContext.model_validate(request.confirmed_context or {})
    if catalog.business_mentions(question, request.as_of) or catalog.explicit_exclusions(question, request.as_of):
        return None
    issuer_text = catalog.issuer_text(question, request.as_of)
    mentions = catalog.mentions(issuer_text)
    mask = list(question)
    for start, end, _ in alias_spans(issuer_text, catalog.companies):
        mask[start:end] = " " * (end - start)
    stated_years = explicit_fiscal_years(question)
    # Strip only the issuer and fiscal-period words. Other user requirements remain in the objective.
    objective = FACT_YEAR.sub(" ", "".join(mask))
    objective = re.sub(r"\s+(?:and|vs\.?|to|和|与|到|至)\s+", " ", objective, flags=re.IGNORECASE)
    objective = re.sub(r"^(?:按|的|for|in|of)\s+|\s+(?:for|in|of)$", "", objective.strip(), flags=re.IGNORECASE)
    objective = re.sub(r"\s+", " ", objective).strip()
    if not (REQUEST.fullmatch(objective) or DIRECT_METRIC.fullmatch(objective)):
        return None
    if len(mentions) > 1:
        return None
    focus = context.latest_focus if context else None
    source = None
    confirmed = {c.ticker for c in scope.companies or []}
    if scope.ticker:
        confirmed.add(scope.ticker)
    if scope.report_document_id:
        filing = catalog.by_id.get(scope.report_document_id)
        if filing is None:
            return None
        confirmed.add(filing.ticker)
    tickers = mentions or confirmed
    years = stated_years
    if not tickers or not years:
        if (
            not focus or len(focus.tickers) != 1 or not focus.fact_years
            or not (OPENING_METRIC.fullmatch(focus.metric or "") or METRIC.fullmatch(focus.metric or "")
                    or focus.metric == "inventory_days")
            or not CONSOLIDATED.fullmatch(focus.business_scope or "")
            or (tickers and tickers != set(focus.tickers))
            or not context.recent_users or context.recent_users[-1].turn_id != context.latest_focus_turn_id
        ):
            return None
        tickers = tickers or set(focus.tickers)
        years = years or set(focus.fact_years)
        source = context.latest_focus_turn_id
    if len(tickers) != 1 or (confirmed and not tickers <= confirmed) or tickers & set(scope.excluded_tickers):
        return None
    ordered = sorted(years)
    if not 1 <= len(ordered) <= 3 or ordered != list(range(ordered[0], ordered[-1] + 1)):
        return None
    return InventoryDaysCall(
        ticker=next(iter(tickers)), fact_years=tuple(ordered), as_of=request.as_of, history_source_turn_id=source,
    )


def inventory_filings(task, catalog, request):
    """Pin the eligible annual filing for each requested reporting year."""
    scope = ConfirmedContext.model_validate(request.confirmed_context or {})
    if (
        task.as_of != request.as_of or task.ticker in scope.excluded_tickers
        or (scope.ticker and task.ticker != scope.ticker)
        or (scope.companies and task.ticker not in {company.ticker for company in scope.companies})
    ):
        return {}
    report_years = scope.report_years
    if scope.companies:
        report_years = next((c.report_years for c in scope.companies if c.ticker == task.ticker), [])
    filings = {}
    for year in task.fact_years:
        if report_years and year not in report_years:
            continue
        versions = [
            f for f in catalog.by_company_year.get((task.ticker, year), ())
            if f.form in {"10-K", "10-K/A"} and f.filed_at <= str(task.as_of)
            and (not scope.report_document_id or scope.report_document_id == f.id)
        ]
        # An eligible amendment requires explicit original-filing scope before using these inputs.
        if len(versions) == 1 and versions[0].form == "10-K":
            filing = versions[0]
            filings[filing.id] = filing
    return filings if len(filings) == len(task.fact_years) else {}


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
    inputs = data["inputs"]
    plan = data["plan"]
    request = Request(
        question=inputs["original_question"], as_of=plan["as_of"],
        reading_context=inputs.get("reading_context", ""), confirmed_context=inputs.get("confirmed_context"),
    )
    task = bind_inventory_days(request, context, catalog)
    if task is None:
        return None
    intent = (data.get("conversation_resolution") or {}).get("intent") or {}
    companies = {c["ticker"]: c["report_years"] for c in plan["companies"]}
    needs = plan["needs"]
    if not needs:
        return None
    # The admitted RAG evidence must match this typed calculation's bound scope.
    if (
        set(companies) != {task.ticker} or not set(task.fact_years) <= set(companies[task.ticker])
        or (intent and (
            intent.get("tickers") != [task.ticker] or set(intent.get("fact_years") or []) != set(task.fact_years)
            or not CONSOLIDATED.fullmatch(intent.get("business_scope") or "")
            or (task.history_source_turn_id
                and task.history_source_turn_id not in (intent.get("history_source_turn_ids") or []))
        ))
    ):
        return missing_inventory_days(needs[0]["id"], request.question, "plan_scope_conflict", task)
    filings = inventory_filings(task, catalog, request)
    evidence = [e for e in data["runtime_evidence"] if e["document_id"] in filings]
    rows = inventory_days(evidence, filings, read_blocks, task.fact_years) if filings else None
    answer = (
        render_answer(needs[0]["id"], rows, task.ticker, request.question.isascii())
        if rows else missing_inventory_days(needs[0]["id"], request.question, "operands_unverified", task)
    )
    answer["arithmetic_audit"].update(
        tool=task.model_dump(mode="json"), supporting_need_ids=[need["id"] for need in needs],
    )
    return answer


def missing_inventory_days(need_id, question, reason, task):
    text = (
        "I cannot verify comparable opening and closing inventory, cost of goods sold, and actual fiscal days "
        "from the available annual sources."
        if question.isascii() else "当前年报证据无法核实同一口径的期初库存、期末库存、营业成本和实际财年天数，无法给出可靠的周转天数。"
    )
    return {
        "answer": text, "prompt_version": VERSION, "model_called": False,
        "arithmetic_audit": {"tool": task.model_dump(mode="json"), "reason": reason, "rows": []},
        "structured_answer": {"sections": [{
            "need_id": need_id, "status": "missing", "answer": "", "citations": [], "missing_evidence": [text],
        }], "limitations": []},
    }


def render_answer(need_id, rows, ticker, english):
    display = [
        Decimal(row["inventory_days"]).quantize(Decimal(".01"), rounding=ROUND_HALF_UP) for row in rows
    ]
    first, last = display[0], display[-1]
    refs = list(dict.fromkeys(cite for row in rows for cite in row["citations"]))
    citation_text = "".join(f"[{cite}]" for cite in refs)
    if english:
        direction = "fell" if last < first else "rose" if last > first else "was unchanged at this precision"
        series = ", ".join(f"FY{row['year']} **{value} days**" for row, value in zip(rows, display, strict=True))
        trend = f" {direction} from the first to the last year" if len(rows) > 1 else ""
        headline = f"{ticker}'s estimated annual inventory days{trend} — {series} {citation_text}."
        formula = "Inventory days = (opening inventory + closing inventory) / 2 / cost of goods sold × actual fiscal days."
    else:
        direction = "缩短" if last < first else "延长" if last > first else "按显示精度持平"
        series = "，".join(f"FY{row['year']} 约 **{value} 天**" for row, value in zip(rows, display, strict=True))
        trend = f"从首年到末年{direction}" if len(rows) > 1 else ""
        headline = f"{ticker} 的年度库存周转天数{trend}，{series}{citation_text}。"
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
