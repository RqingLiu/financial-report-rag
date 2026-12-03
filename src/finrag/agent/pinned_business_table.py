"""Answer a confirmed row or adjacent-year comparison from a reused annual table."""

import re
from dataclasses import dataclass

from finrag.agent.presentation import rehydrate
from finrag.agent.scope import explicit_fiscal_years
from finrag.agent.state import PresentationSnapshot, ResolvedIntent, TurnResult
from finrag.answering.segment_change import (
    AMOUNT_REQUEST,
    BUSINESS_TRANSLATIONS,
    DIRECTION_REQUEST,
    MEASURES,
    annual_business_row,
    render_change,
)
from finrag.answering.statement_lookup import SCALES
from finrag.retrieval.context import complete_cited_blocks

LABEL = r"(?P<label>[\w .&-]{1,64}?)"
FY = r"FY\s*(?P<year>20\d{2}|\d{2})"
METRIC = r"(?P<metric>净营收|营收|营业收入|收入|销售额|经营利润|营业利润)"
TABLE_PREFIX = (
    r"(?P<anchor>(?:这|该)(?:张|份|个)表(?:格)?(?:里|中)|(?:新|另|再)列(?:一项|一个|一下)?)"
)
ENDING = r"(?:是多少|多少|呢)?[？?。]?\s*(?:单独回答[。.]?)?"
LOOKUP = (
    re.compile(rf"{TABLE_PREFIX}\s*{LABEL}\s*{FY}\s*(?:的)?\s*{METRIC}{ENDING}", re.IGNORECASE),
    re.compile(rf"{TABLE_PREFIX}\s*{FY}\s*{LABEL}\s*(?:的)?\s*{METRIC}{ENDING}", re.IGNORECASE),
)
PREVIOUS = re.compile(
    r"(?:它|该项|这一项|这个分部)?(?:的)?(?:前一年|上一年|上一财年)(?:是)?(?:多少|呢)?[？?。]"
    r"|(?:and )?(?:what about|how much was it in) (?:the )?previous fiscal year[?.]?",
    re.IGNORECASE,
)
NAMED_ROW = "named_row_in_cited_business_table"
PRIOR_FY = "previous_fiscal_year_in_cited_business_table"
CHANGE = "annual_change_in_cited_business_table"
VERSION = "pinned-annual-business-table-v1"


@dataclass(frozen=True)
class TableQuestion:
    operation: str
    metric: str = ""
    label: str = ""
    year: int | None = None
    same_table: bool = False


def pinned_table_question(question):
    raw = question.strip()
    for pattern in LOOKUP:
        if match := pattern.fullmatch(raw):
            year = int(match["year"]) + (2000 if len(match["year"]) == 2 else 0)
            label = match["label"].strip().removesuffix("的").strip()
            if label and not re.search(r"(?:和|以及|或|对比|比较|并列|再查|增长|占比)", label):
                return TableQuestion(
                    "lookup", match["metric"], label, year, match["anchor"][0] in "这该"
                )
    if PREVIOUS.fullmatch(raw):
        return TableQuestion("prior_year")
    if AMOUNT_REQUEST.fullmatch(raw) or DIRECTION_REQUEST.fullmatch(raw):
        return TableQuestion("change")
    return None


def resolve_scope(query, question, focus, prior):
    if query.operation == "lookup":
        if not query.same_table and prior.result.reason not in {NAMED_ROW, PRIOR_FY, CHANGE}:
            return None
        return query.metric, query.label, query.year, query.year
    if len(focus.fact_years) != 1 or not focus.business_scope or not focus.metric:
        return None
    if query.operation == "prior_year" and prior.result.reason == NAMED_ROW:
        current = focus.fact_years[0]
        return focus.metric, focus.business_scope, current, current - 1
    if query.operation == "change" and prior.result.reason == PRIOR_FY:
        current = focus.fact_years[0] + 1
        if explicit_fiscal_years(question) - {current}:
            return None
        return focus.metric, focus.business_scope, current, focus.fact_years[0]
    return None


def find_row(evidence, catalog, read_blocks, printed_label, headings):
    candidates = []
    for citation, items in complete_cited_blocks(evidence.values(), read_blocks).items():
        for block in items.values():
            if block.kind != "table" or block.section not in {"Item 8", "Item 15"}:
                continue
            doc = catalog.by_id[block.document_id]
            row = annual_business_row(block.text, doc.period_end, printed_label, headings)
            if row:
                candidates.append((citation, doc, row))
    fingerprints = {
        (doc.fiscal_year, row.periods, row.amounts, row.scale, row.currency)
        for _, doc, row in candidates
    }
    if len(fingerprints) != 1:
        return None
    return next((c for c in candidates if c[1].form == "10-K"), candidates[0])


def reuse_pinned_business_table(prepared, store):
    request, context, prior = (
        prepared.request,
        prepared.planning_context,
        prepared.presentation_prior,
    )
    focus = context.latest_focus if context else None
    query = pinned_table_question(request.question)
    if (
        not query
        or not focus
        or len(focus.tickers) != 1
        or not prior
        or prior.id != context.latest_focus_turn_id
        or not prior.result
        or prior.result.outcome != "answered"
        or prior.result.error_code
        or context.pending_clarification
        or context.comparison_status != "inactive"
        or not (snapshot := prior.result.presentation)
        or not (scope := resolve_scope(query, request.question, focus, prior))
    ):
        return None
    metric, label, report_year, fact_year = scope
    ticker = focus.tickers[0]
    catalog = store.catalog()
    if catalog.mentions(request.question) - {ticker}:
        return None
    measure = next(
        (
            (headings, name)
            for expression, headings, name in MEASURES
            if expression.fullmatch(metric)
        ),
        None,
    )
    if not measure:
        return None
    headings, name = measure
    source = rehydrate(snapshot, request, store) or {}
    evidence = {
        key: {**e, "citation": key}
        for key, e in source.items()
        if e["ticker"] == ticker
        and e["fiscal_year"] == report_year
        and e["document_id"] in prior.result.report_document_ids
        and catalog.by_id.get(e["document_id"])
        and catalog.by_id[e["document_id"]].form in {"10-K", "10-K/A"}
    }
    printed_label = BUSINESS_TRANSLATIONS.get(label, label)
    match = find_row(evidence, catalog, store.block_payloads, printed_label, headings)
    if not match:
        return None
    citation, doc, row = match
    item = evidence[citation]
    if query.operation == "change":
        generation = render_change(
            {
                "inputs": {"original_question": request.question},
                "runtime_evidence": [item],
                "plan": {"needs": [{"id": "n1"}]},
            },
            row,
            citation,
            ticker,
            label,
            name,
            report_year,
            fact_year,
        )
        if not generation:
            return None
        reason, years = CHANGE, sorted((report_year, fact_year))
    else:
        index = 0 if report_year == fact_year else 1
        generation = render_amount(
            request.question, citation, ticker, label, row, name, index, report_year, fact_year
        )
        reason, years = (NAMED_ROW if index == 0 else PRIOR_FY), [fact_year]
    answer = generation["answer"]
    result = TurnResult(
        outcome="answered",
        answer=answer,
        route="reuse_evidence",
        reason=reason,
        resolved_question=request.question,
        source_turn_ids=[prior.id],
        report_document_ids=[doc.id],
        resolved_intent=ResolvedIntent(
            question=request.question,
            tickers=[ticker],
            fact_years=years,
            metric=metric,
            business_scope=label,
            history_source_turn_ids=[prior.id],
        ),
        citation_map={
            citation: {"source_turn_id": prior.id, "previous_id": citation, "document_id": doc.id}
        },
        presentation=PresentationSnapshot(
            as_of=request.as_of,
            statements=[answer],
            citations={citation: snapshot.citations[citation]},
        ),
        pending_action="clear",
        prompt_id=VERSION,
    )
    return (
        result,
        item,
        {
            **generation,
            "prompt_version": VERSION,
            "source": "src/finrag/agent/pinned_business_table.py",
        },
    )


def render_amount(question, citation, ticker, label, row, name, index, report_year, fact_year):
    amount, end = row.amounts[index], row.periods[index]
    if re.search(r"[\u3400-\u9fff]", question):
        suffix = "美元" if row.currency == "USD" else "（原表以 $ 列示）"
        unit = SCALES[row.scale] + suffix
        basis = f"，取自 FY{report_year} 年报的上年比较列" if index else ""
        text = f"{ticker} {label}{name[0]} FY{fact_year}（截至 {end}）为 **{amount:,f} {unit}**{basis}[{citation}]。"
    else:
        scale = row.scale.removesuffix("s")
        unit = f"{scale} USD" if row.currency == "USD" else f"{scale} (shown as $)"
        basis = f" in the comparative column of the FY{report_year} filing" if index else ""
        text = f"{ticker} {label} {name[1]} for FY{fact_year} (ended {end}) was **{amount:,f} {unit}**{basis} [{citation}]."
    return {
        "answer": text,
        "model_called": False,
        "structured_answer": {
            "sections": [
                {
                    "need_id": "n1",
                    "status": "supported",
                    "answer": text,
                    "citations": [citation],
                    "missing_evidence": [],
                },
            ],
            "limitations": [],
        },
        "source_value": {
            "amount": str(amount),
            "period_end": str(end),
            "unit": unit,
            "row": row.quote,
        },
        "structural_validation": "verified complete table, named metric, period column and unit",
    }
