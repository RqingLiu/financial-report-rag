"""Answer an absolute annual change from a complete, cited business table."""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, DecimalException

from finrag.agent.scope import explicit_fiscal_years
from finrag.answering.calculations import Worksheet, execute_worksheet, numeric
from finrag.answering.segment_margin import YEAR_HEADER, row_amounts
from finrag.answering.statement_lookup import SCALES, UNITS, column_date
from finrag.retrieval.context import complete_cited_blocks

AMOUNT_REQUEST = re.compile(
    r"(?:(?:那|顺便|顺带|再|也)\s*)?(?:给(?:我)?(?:个|一下)?|算(?:一下|下)?|说(?:一下|下)?)?"
    r"(?:同比)?(?:绝对)?(?:增减额|变化额|差额|变动额)(?:是多少|多少)?[？?。]?"
    r"|(?:and\s+)?(?:what (?:is|was) the |give me the )?(?:absolute |year-over-year )?"
    r"(?:change in amount|difference in amount|absolute change)[?.]?",
    re.IGNORECASE,
)
DIRECTION_REQUEST = re.compile(
    r"(?:(?:这|那)(?:项|个|一项))?(?:从(?:前一年|上(?:一)?年)到\s*FY\s*(?:20)?\d{2}\s*)?"
    r"(?:同比)?(?:是)?(?:升还是降|涨还是跌|增加还是减少)[？?。]?"
    r"|(?:and )?did (?:it|that) (?:rise or fall|increase or decrease)(?: year over year)?[?.]?",
    re.IGNORECASE,
)
MEASURES = (
    (
        re.compile(r"(?:净)?(?:营收|营业收入|收入|销售额)|(?:net )?(?:revenue|sales)", re.IGNORECASE),
        {"net revenue", "net sales", "revenues", "revenue"},
        ("营收", "revenue"),
    ),
    (
        re.compile(r"经营利润|营业利润|operating (?:income|profit)", re.IGNORECASE),
        {"operating income", "operating income (loss)", "operating profit"},
        ("经营利润", "operating income"),
    ),
)
# Financial vocabulary, applied only to a unique verbatim label in a scoped filing table.
BUSINESS_TRANSLATIONS = {"数据中心": "Data Center"}
VERSION = "verified-annual-segment-change-v1"

BUSINESS_SCOPE_SUFFIX = re.compile(
    r"(?:报告分部|经营分部|终端市场|分部|业务|产品线)$"
    r"|\s+(?:(?:reportable|operating|business)\s+)?segment$"
    r"|\s+(?:end[ -]market|business line|product line)$", re.IGNORECASE,
)


def business_label(scope):
    """Extract a row label. The reported basis still comes from the source table."""
    label = BUSINESS_SCOPE_SUFFIX.sub("", scope.strip()).strip()
    return BUSINESS_TRANSLATIONS.get(label, label)


@dataclass(frozen=True)
class ComparableRow:
    periods: tuple[date, date]
    amounts: tuple[Decimal, Decimal]
    scale: str
    currency: str
    quote: str


def annual_business_row(text, period_end, label, headings):
    rows = [[cell.strip() for cell in line.split("|")] for line in text.splitlines()]
    year_headers = [i for i, row in enumerate(rows) if YEAR_HEADER.search(" ".join(row))]
    if len(year_headers) != 1 or year_headers[0] + 3 >= len(rows):
        return None
    header = year_headers[0]
    periods = [column_date(cell) for cell in rows[header + 1] if cell]
    end = column_date(period_end)
    if (
        not end or not 2 <= len(periods) <= 4 or None in periods
        or len(set(periods)) != len(periods) or max(periods) != end
    ):
        return None
    previous = sorted(periods)[-2]
    if not 350 <= (end - previous).days <= 380:
        return None
    unit = UNITS.fullmatch(" ".join(filter(None, rows[header + 2])))
    body = rows[header + 3 :]
    starts = [
        i for i, row in enumerate(body)
        if row[0].casefold().rstrip(":") in headings and not any(row[1:])
    ]
    if not unit or len(starts) != 1:
        return None
    group = []
    remaining = body[starts[0] + 1 :]
    for i, row in enumerate(remaining):
        if not row[0]:
            break
        if not any(row[1:]):
            # A subheading within a metric has a matching displayed subtotal.
            subtotal = "total " + row[0].casefold().rstrip(":")
            if not any(r[0].casefold() == subtotal for r in remaining[i + 1 :]):
                break
            continue
        if row[0].casefold() in {"total " + h for h in headings}:
            break
        group.append(row)
    matching = [row for row in group if row[0].casefold() == label.casefold()]
    if len(matching) != 1 or not (amounts := row_amounts(matching[0], len(periods))):
        return None
    currency = (unit[2] or "").casefold()
    if currency not in {"", "dollars", "u.s. dollars", "usd"}:
        return None
    if not currency and not any("$" in r[1:] for r in group):
        return None
    currency = "USD" if currency in {"u.s. dollars", "usd"} else "printed_dollar"
    try:
        pair = numeric(amounts[periods.index(end)]), numeric(amounts[periods.index(previous)])
    except (ValueError, DecimalException):
        return None
    return ComparableRow(
        (end, previous), pair, unit[1].casefold(), currency,
        "|".join(matching[0]),
    )


def verified_segment_change(data, context, catalog, read_blocks):
    question = data["inputs"]["original_question"].strip()
    if not (AMOUNT_REQUEST.fullmatch(question) or DIRECTION_REQUEST.fullmatch(question)):
        return None
    intent = (data.get("conversation_resolution") or {}).get("intent") or {}
    tickers, years = intent.get("tickers", []), sorted(set(intent.get("fact_years", [])))
    scope, metric = intent.get("business_scope") or "", intent.get("metric") or ""
    plan, focus = data["plan"], context.latest_focus
    if (
        len(tickers) != 1 or len(years) != 2 or years[1] - years[0] != 1
        or explicit_fiscal_years(question) - {years[1]} or not scope
        or intent.get("comparison_source_turn_id")
        or intent.get("unit") or not 1 <= len(plan["needs"]) <= 2
        or [row["ticker"] for row in plan["companies"]] != tickers
        or context.pending_clarification or context.comparison_status != "inactive"
        or not focus or context.latest_focus_turn_id not in intent.get("history_source_turn_ids", [])
        or focus.tickers != tickers or not focus.fact_years or not set(focus.fact_years) <= set(years)
        or (focus.business_scope or "").strip().casefold() != scope.strip().casefold()
    ):
        return None
    measure = next(((headings, name) for pattern, headings, name in MEASURES
                    if pattern.fullmatch(metric.strip()) and pattern.fullmatch((focus.metric or "").strip())),
                   None)
    if not measure:
        return None
    headings, name = measure
    label = BUSINESS_TRANSLATIONS.get(scope, scope)
    ticker, prior, current = tickers[0], *years
    source_years = set(plan["companies"][0]["report_years"])
    if current not in source_years:
        return None
    source_cutoff = plan["as_of"]
    evidence = []
    for item in data["runtime_evidence"]:
        filing = catalog.by_id.get(item["document_id"])
        if (
            filing and filing.ticker == ticker and filing.fiscal_year == current
            and filing.filed_at <= source_cutoff and filing.form in {"10-K", "10-K/A"}
            and label.casefold() in item["text"].casefold()
        ):
            evidence.append(item)
    blocks = complete_cited_blocks(evidence, read_blocks)
    matches = []
    for citation, complete in blocks.items():
        for block in complete.values():
            if block.kind != "table" or block.section != "Item 8":
                continue
            filing = catalog.by_id[block.document_id]
            if row := annual_business_row(block.text, filing.period_end, label, headings):
                matches.append((citation, row))
    distinct = {(row.periods, row.amounts, row.scale, row.currency) for _, row in matches}
    if len(distinct) != 1:
        return None
    citation, row = matches[0]
    return render_change(data, row, citation, ticker, scope, name, current, prior)


def render_change(data, row, citation, ticker, scope, name, current, prior):
    unit = f"{row.currency}_{row.scale}"
    audit = execute_worksheet(
        Worksheet(
            values=[
                {"id": key, "label": f"FY{year}", "value": str(amount), "quote": row.quote,
                 "unit": unit, "citation": citation}
                for key, year, amount in zip(("current", "prior"), (current, prior), row.amounts, strict=True)
            ],
            calculations=[
                {"id": "change", "label": "Annual change", "expression": "current-prior", "unit": unit},
            ],
        ),
        data["runtime_evidence"],
    )
    if audit["rejected"] or len(audit["results"]) != 1:
        return None
    delta = Decimal(audit["results"][0]["value"])
    actual, previous = row.amounts
    if re.search(r"[\u3400-\u9fff]", data["inputs"]["original_question"]):
        direction = "增加" if delta > 0 else "减少" if delta < 0 else "持平，变化额为"
        suffix = "美元" if row.currency == "USD" else "（原表以 $ 列示）"
        unit = SCALES[row.scale] + suffix
        conclusion = (
            f"{ticker} {scope}{name[0]} FY{current} 比 FY{prior} {direction} "
            f"**{abs(delta):,f} {unit}**[{citation}]。"
        )
        details = (
            f"按同一份年报的业务表，用 FY{current}（截至 {row.periods[0]}）的 {actual:,f} "
            f"减去 FY{prior}（截至 {row.periods[1]}）的 {previous:,f}[{citation}]。"
        )
        joiner = ""
    else:
        direction = "rose by" if delta > 0 else "fell by" if delta < 0 else "changed by"
        scale = row.scale.removesuffix("s")
        unit = f"{scale} USD" if row.currency == "USD" else f"{scale} (shown as $)"
        conclusion = (
            f"{ticker} {scope} {name[1]} {direction} **{abs(delta):,f} {unit}** "
            f"in FY{current} compared with FY{prior} [{citation}]."
        )
        details = (
            f"The same annual table gives {actual:,f} for FY{current} (ended {row.periods[0]}) and "
            f"{previous:,f} for FY{prior} (ended {row.periods[1]}) in those units [{citation}]."
        )
        joiner = " "
    needs = data["plan"]["needs"]
    answer = joiner.join((conclusion, details))
    section_texts = [answer] if len(needs) == 1 else [details, conclusion]
    return {
        "answer": answer,
        "prompt_version": VERSION,
        "model_called": False,
        "structured_answer": {"sections": [
            {"need_id": need["id"], "status": "supported", "answer": text,
             "citations": [citation], "missing_evidence": []}
            for need, text in zip(needs, section_texts, strict=True)
        ], "limitations": []},
        "structural_validation": "verified same-table operands, fiscal period ends, and unit",
        "arithmetic_audit": audit,
        "source": "src/finrag/answering/segment_change.py",
    }
