"""Compute annual revenue growth using dated, same-basis comparative table cells."""

import re
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, DecimalException
from itertools import pairwise

from finrag.agent.planner import Request
from finrag.agent.presentation import rehydrate_citations
from finrag.agent.state import PresentationCitation, PresentationSpan
from finrag.answering.calculations import Worksheet, execute_worksheet, numeric
from finrag.answering.generation import ScopeBoundAnswer, validate_sections
from finrag.answering.segment_change import BUSINESS_TRANSLATIONS, MEASURES, business_label
from finrag.answering.segment_margin import YEAR_HEADER, row_amounts
from finrag.answering.statement_lookup import SCALES, UNITS, column_date
from finrag.core.models import Block
from finrag.retrieval.context import complete_cited_blocks

REQUEST = re.compile(
    r"(?:(?:那|所以|那么)[，,\s]*)?(?:同比)?(?:收入|营收)?(?:增速|增长率)"
    r"(?:是不是|是否|有没(?:有)?)?(?:也)?(?:越来越快|逐年加快|在加快|在放缓|变快了|变慢了|在加快还是放缓)"
    r"(?:吗)?[？?。]?"
    r"|(?:and )?(?:is|was|has) (?:its |the )?(?:annual |year-over-year )?"
    r"(?:revenue )?growth (?:accelerating|accelerated|slowing|slowed)[?.]?",
    re.IGNORECASE,
)
GROWTH_METRIC = re.compile(
    r"(?:营收|收入)(?:同比)?(?:增速|增长率)|revenue growth(?: rate)?", re.IGNORECASE
)
CAUSE = re.compile(
    r"驱动因素|归因|原因|管理层.{0,16}解释|\b(?:growth drivers|reasons?|causes?)\b", re.IGNORECASE
)
GROWTH_NEED = re.compile(r"增速|增长率|同比|\b(?:growth|year.over.year)\b", re.IGNORECASE)
CAPTION_BASIS = {
    "end_market": re.compile(r"\b(?:end|specialized) markets?\b", re.IGNORECASE),
    "product": re.compile(r"\bproduct (?:lines?|categories|groups?)\b", re.IGNORECASE),
}
HEADING_BASIS = {
    "revenue by end market": "end_market",
    "revenue by end markets": "end_market",
    "revenue by product category": "product",
    "revenue by product categories": "product",
    "revenue by product line": "product",
}
VERSION = "verified-annual-revenue-growth-v1"


@dataclass(frozen=True)
class RevenueTable:
    basis: str
    unit: tuple[str, str]
    data: dict[int, tuple[date, Decimal]]
    quote: str
    citation: str


def table_values(block, caption, filing, label, citation):
    rows = [[cell.strip() for cell in line.split("|")] for line in block.text.splitlines()]
    header = [i for i, row in enumerate(rows) if YEAR_HEADER.search(" ".join(row))]
    if len(header) != 1 or header[0] + 3 >= len(rows):
        return None
    i = header[0]
    periods = [column_date(cell) for cell in rows[i + 1] if cell]
    closing = column_date(filing.period_end)
    if (
        not closing
        or not 2 <= len(periods) <= 4
        or None in periods
        or len(set(periods)) != len(periods)
        or max(periods) != closing
    ):
        return None
    descending = sorted(periods, reverse=True)
    if not all(350 <= (a - b).days <= 380 for a, b in pairwise(descending)):
        return None
    heading, *units = rows[i + 2]
    heading = heading.casefold().rstrip(":")
    basis = HEADING_BASIS.get(heading)
    matches = [
        marker
        for marker, pattern in CAPTION_BASIS.items()
        if re.search(r"\b(?:revenue|net sales)\b", caption, re.IGNORECASE)
        and pattern.search(caption)
    ]
    if basis and set(matches) - {basis}:
        return None
    if not basis and heading in {"revenue", "net revenue", "net sales"} and len(matches) == 1:
        basis = matches[0]
    unit = UNITS.fullmatch(" ".join(filter(None, units)))
    body = rows[i + 3 :]
    matching = [row for row in body if row[0].casefold() == label.casefold()]
    if not basis or not unit or len(matching) != 1:
        return None
    row = matching[0]
    values = row_amounts(row, len(periods))
    currency = (unit[2] or "").casefold()
    if not values or (not currency and "$" not in row):
        return None
    currency = "USD" if currency in {"u.s. dollars", "usd"} else "printed_dollar"
    try:
        points = {
            filing.fiscal_year - k: (d, numeric(values[periods.index(d)]))
            for k, d in enumerate(descending)
        }
    except (ValueError, DecimalException):
        return None
    if min(v for _, v in points.values()) <= 0:
        return None
    return RevenueTable(basis, (unit[1].casefold(), currency), points, "|".join(row), citation)


def rate_sources(tables, years, scope):
    if not tables or len({(t.basis, t.unit) for t in tables}) != 1:
        return None
    basis = tables[0].basis
    if (
        basis == "end_market"
        and re.search(r"分部|产品|segment|product", scope, re.IGNORECASE)
        or basis == "product"
        and re.search(r"分部|终端市场|segment|end market", scope, re.IGNORECASE)
    ):
        return None
    selected = {}
    for year in [years[0] - 1, *years]:
        points = {t.data[year] for t in tables if year in t.data}
        if len(points) != 1:
            return None
        if year in years:
            table = next((t for t in tables if {year - 1, year} <= t.data.keys()), None)
            if not table:
                return None
            selected[year] = table
    return selected


def published_revenue_tables(store, request, filings, label, evidence):
    """Read bounded published windows when admitted excerpts lack the comparison base."""
    tables, pins = [], {}
    next_id = max((int(item["citation"][1:]) for item in evidence
                   if re.fullmatch(r"E\d+", item["citation"])), default=0)
    for filing in sorted(filings.values(), key=lambda f: (f.fiscal_year, f.id)):
        publication = store.publication(filing.id)
        if not publication:
            return [], {}
        blocks = {
            block.ordinal: block for row in store.source_segment_blocks(filing.id, label)
            if (block := Block.model_validate(row["payload"])).document_id == filing.id
        }
        for ordinal, block in blocks.items():
            if block.kind != "table" or block.section not in {"Item 8", "Item 15"} or len(block.text) > 16000:
                continue
            preceding = blocks.get(ordinal - 1)
            caption = preceding if preceding and preceding.section == block.section else None
            cite = f"E{next_id + len(pins) + 1}"
            if parsed := table_values(block, caption.text if caption else "", filing, label, cite):
                tables.append(parsed)
                parts = (caption, block) if caption else (block,)
                pins[cite] = PresentationCitation(
                    document_id=filing.id, document_hash=filing.sha256, publication_id=publication["signature"],
                    chunk_id=block.id, spans=[PresentationSpan(block_id=b.id, start=b.start, end=b.end) for b in parts],
                )
    admitted = rehydrate_citations(pins, request, store) if pins else None
    return (tables, admitted) if admitted else ([], {})


def verified_revenue_growth(data, context, catalog, read_blocks, store=None):
    question = data["inputs"]["original_question"].strip()
    if not REQUEST.fullmatch(question):
        return None
    intent = (data.get("conversation_resolution") or {}).get("intent") or {}
    plan, focus = data["plan"], context.latest_focus
    tickers = intent.get("tickers") or []
    scope = (intent.get("business_scope") or "").strip()
    years = sorted(set(intent.get("fact_years") or []))
    revenue_metric = MEASURES[0][0]
    label = business_label(scope)
    metric_aliases = {label, *(name for name, translated in BUSINESS_TRANSLATIONS.items() if translated == label)}

    def matches_metric(metric, *, allow_growth=False):
        # The scope may be repeated as a prefix in either language.
        metric = (metric or "").strip()
        names = [metric] + [
            metric[len(alias):].strip() for alias in metric_aliases
            if alias and metric.casefold().startswith(alias.casefold())
        ]
        return any(revenue_metric.fullmatch(name) or (allow_growth and GROWTH_METRIC.fullmatch(name))
                   for name in names)

    if (
        len(tickers) != 1
        or not 2 <= len(years) <= 4
        or years != list(range(years[0], years[-1] + 1))
        or not scope
        or not focus
        or focus.tickers != tickers
        or set(focus.fact_years) != set(years)
        or not label
        or business_label(focus.business_scope or "").casefold() != label.casefold()
        or not matches_metric(focus.metric)
        or not matches_metric(intent.get("metric"), allow_growth=True)
        or context.latest_focus_turn_id not in intent.get("history_source_turn_ids", [])
        or intent.get("comparison_source_turn_id")
        or context.pending_clarification
        or context.comparison_status != "inactive"
        or [c["ticker"] for c in plan["companies"]] != tickers
    ):
        return None
    needs = plan["needs"]
    cause = [n["id"] for n in needs if CAUSE.search(n["description"])]
    quantitative = [
        n["id"] for n in needs if n["id"] not in cause and GROWTH_NEED.search(n["description"])
    ]
    # A projection may retain a search hint about drivers as its only need.
    # The complete, single-purpose user request and bound metric take precedence.
    if len(needs) == 1 and (needs[0].get("source_quote") or "").strip() == question:
        quantitative, cause = [needs[0]["id"]], []
    if len(quantitative) != 1 or len(quantitative) + len(cause) != len(needs):
        return None
    prior = next((turn.question for turn in context.recent_users if turn.turn_id == context.latest_focus_turn_id), "")
    requested_basis = f"{prior}\n{question}" if prior else scope
    reports = set(plan["companies"][0]["report_years"])
    eligible = {
        f.id: f
        for f in catalog.filings
        if f.ticker == tickers[0]
        and f.fiscal_year in reports
        and f.filed_at <= plan["as_of"]
        and f.form in {"10-K", "10-K/A"}
    }
    evidence = [
        e
        for e in data["runtime_evidence"]
        if e["document_id"] in eligible and label.casefold() in e["text"].casefold()
    ]
    candidates = []
    for citation, blocks in complete_cited_blocks(evidence, read_blocks).items():
        potentially_relevant = {b.ordinal: b for b in blocks.values()}
        for block in blocks.values():
            if block.kind != "table" or block.section not in {"Item 8", "Item 15"}:
                continue
            preceding = potentially_relevant.get(block.ordinal - 1)
            caption = preceding.text if preceding and preceding.section == block.section else ""
            if table := table_values(block, caption, eligible[block.document_id], label, citation):
                candidates.append(table)
    if selected := rate_sources(candidates, years, requested_basis):
        return calculate_growth(data, tickers[0], label, quantitative[0], cause, selected)
    if store is None or not 1 <= len(eligible) <= 8:
        return None
    request = Request(
        question=question, as_of=plan["as_of"], confirmed_context=data["inputs"].get("confirmed_context"),
    )
    extra, admitted = published_revenue_tables(store, request, eligible, label, data["runtime_evidence"])
    if not (selected := rate_sources([*candidates, *extra], years, requested_basis)):
        return None
    needed = {table.citation for table in selected.values()}
    additions = [{"citation": key, **item} for key, item in admitted.items() if key in needed]
    result = calculate_growth(
        {**data, "runtime_evidence": [*data["runtime_evidence"], *additions]},
        tickers[0], label, quantitative[0], cause, selected,
    )
    if result:
        data["runtime_evidence"].extend(additions)
        result["arithmetic_audit"]["published_statement_citations"] = [item["citation"] for item in additions]
    return result


def calculate_growth(data, ticker, scope, need_id, omitted, selected):
    values, formulas = [], []
    for year, table in selected.items():
        for key, fy in (("before", year - 1), ("after", year)):
            values.append(
                {
                    "id": f"{key}{year}",
                    "value": str(table.data[fy][1]),
                    "citation": table.citation,
                    "unit": "_".join(table.unit),
                    "label": f"FY{fy} revenue",
                    "quote": table.quote,
                }
            )
        formulas.append(
            {
                "id": f"growth{year}",
                "label": f"FY{year} YoY revenue growth",
                "expression": f"(after{year}-before{year})/before{year}*100",
                "unit": "percent",
            }
        )
    audit = execute_worksheet(
        Worksheet(values=values, calculations=formulas), data["runtime_evidence"]
    )
    if audit["rejected"] or len(audit["results"]) != len(selected):
        return None
    rates = [Decimal(result["value"]) for result in audit["results"]]
    points = list(zip(selected, selected.values(), rates, strict=True))
    opening, first, _ = points[0]
    base = first.data[opening - 1][1]
    zh = bool(re.search(r"[\u3400-\u9fff]", data["inputs"]["original_question"]))
    scale, currency = first.unit
    if zh:
        unit = SCALES[scale] + ("美元" if currency == "USD" else "（原表以 $ 列示）")
        basis = "终端市场" if first.basis == "end_market" else "产品"
        heading = f"{ticker} {scope}收入按年报的{basis}口径，金额单位为{unit}。"
        base_text = f"FY{opening - 1} 的比较基数为 {base:,f}[{first.citation}]。"
    else:
        unit = f"{scale} of USD" if currency == "USD" else f"{scale} (shown as $)"
        basis = "end-market" if first.basis == "end_market" else "product"
        heading = f"{ticker} {scope} revenue follows the filing’s {basis} breakdown, in {unit}. "
        base_text = f"The FY{opening - 1} comparison base was {base:,f} [{first.citation}]."
    measurements = []
    for year, table, rate in points:
        period, amount = table.data[year]
        display = rate.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        measurements.append(
            f"FY{year}（{period}）{amount:,f}，同比 {display:.2f}%[{table.citation}]"
            if zh
            else f"FY{year} ({period}) {amount:,f}, up {display:.2f}% YoY [{table.citation}]"
            if rate >= 0
            else f"FY{year} ({period}) {amount:,f}, down {abs(display):.2f}% YoY [{table.citation}]"
        )
    steps = list(pairwise(rates))
    if all(before < after for before, after in steps):
        conclusion = (
            "年度同比增速逐年加快。"
            if zh
            else "Annual revenue growth accelerated each year. "
        )
    elif all(before > after for before, after in steps):
        growing = all(r > 0 for r in rates)
        conclusion = (
            ("收入继续增加，但年度同比增速逐年放缓。" if growing else "年度同比增速逐年下降。")
            if zh
            else "Annual revenue growth slowed each year. "
        )
    else:
        conclusion = (
            "年度同比增速没有逐年加快。"
            if zh
            else "Annual revenue growth did not accelerate every year. "
        )
    summaries = "，".join(measurements) + "。" if zh else ". ".join(measurements) + ". "
    answer = conclusion + heading + summaries + base_text
    citations = list(dict.fromkeys(table.citation for _, table, _ in points))
    structured = validate_sections(
        ScopeBoundAnswer(
            sections=[
                {
                    "need_id": need_id,
                    "status": "supported",
                    "answer": answer,
                    "citations": citations,
                    "missing_evidence": [],
                }
            ],
            limitations=[],
            omitted_needs=omitted,
        ),
        data["plan"],
        data["runtime_evidence"],
    )
    return {
        "answer": answer,
        "prompt_version": VERSION,
        "model_called": False,
        "structured_answer": structured.model_dump(mode="json"),
        "structural_validation": "verified same-basis dated comparisons and Decimal rates",
        "arithmetic_audit": audit,
        "source": "src/finrag/answering/revenue_growth.py",
    }
