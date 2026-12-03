"""Read or rescale a consolidated amount from one verified annual publication."""

import re
from decimal import Decimal, localcontext

from finrag.agent.presentation import rehydrate, rehydrate_citations
from finrag.agent.scope import explicit_fiscal_years
from finrag.agent.state import PresentationSnapshot, PresentationSpan, ResolvedIntent, TurnResult
from finrag.answering.statement_lookup import (
    METRICS,
    STATEMENT_TITLES,
    lookup_consolidated_line,
    render_consolidated_line,
    requested_consolidated_line,
    titled_statement_values,
)
from finrag.core.models import Block

EXPLICIT_LINE = re.compile(
    r"(?:公司)?合并(?:口径的?)?(?P<metric>总收入|经营利润|营业利润|毛利润|净利润)"
    r"(?:先)?(?:放一行|写一行|只列金额|给金额)[。.]?\s*"
    r"(?:(?:只给|只看|仅需|仅看)\s*FY\s*(?:20\d{2}|\d{2})[。.]?)?",
    re.IGNORECASE,
)
SCALE_REQUEST = re.compile(
    r"(?:如果|那|再)?(?:把它)?(?:换|改)(?:算)?成(?P<unit>千|百万|十亿)美元(?:呢)?[？?。]"
)
POWERS = {"千": Decimal(1000), "百万": Decimal(1000000), "十亿": Decimal(1000000000)}
AMOUNT_REASON = "verified_consolidated_statement_amount"
SCALE_REASON = "verified_consolidated_statement_scale"
VERSION = "verified-published-statement-followup-v1"


def statement_request(question):
    raw = question.strip()
    metric = requested_consolidated_line(raw)
    if metric:
        return metric, None
    if match := EXPLICIT_LINE.fullmatch(raw):
        return METRICS[match["metric"]], None
    if match := SCALE_REQUEST.fullmatch(raw):
        return None, match["unit"]
    return None


def source_statement(store, doc, evidence, snapshot, catalog, labels, *, allow_lookup):
    known = lookup_consolidated_line(
        evidence,
        catalog,
        store.block_payloads,
        ticker=doc.ticker,
        year=doc.fiscal_year,
        labels=labels,
    )
    if known:
        citation = known[0]
        return known, evidence[citation], snapshot.citations[citation]
    if not allow_lookup:
        return None

    blocks = [
        Block.model_validate(row["payload"])
        for row in store.source_statement_blocks(doc.id, STATEMENT_TITLES)
    ]
    found = list(titled_statement_values(blocks, doc, labels))
    if not found or len({(row[1][0], row[1][1], row[1][2]) for row in found}) != 1:
        return None
    parts, value = found[0]
    citation = "E1"
    original = snapshot.citations[next(iter(evidence))]
    pin = original.model_copy(
        update={
            "chunk_id": parts[-1].id,
            "spans": [PresentationSpan(block_id=b.id, start=b.start, end=b.end) for b in parts],
        }
    )
    return (citation, doc, parts[0].text, *value), None, pin


def statement_followup(prepared, store):
    request, context, prior = (
        prepared.request,
        prepared.planning_context,
        prepared.presentation_prior,
    )
    focus = context.latest_focus if context else None
    if (
        not (action := statement_request(request.question))
        or not focus
        or len(focus.tickers) != 1
        or not focus.fact_years
        or not prior
        or prior.id != context.latest_focus_turn_id
        or not prior.result
        or prior.result.outcome != "answered"
        or prior.result.error_code
        or context.pending_clarification
        or context.comparison_status != "inactive"
        or not (snapshot := prior.result.presentation)
    ):
        return None
    measure, scale = action
    stated = explicit_fiscal_years(request.question)
    years = set(focus.fact_years)
    if len(stated) > 1 or stated - years or (not stated and len(years) != 1):
        return None
    year = next(iter(stated or years))
    if scale:
        if prior.result.reason not in {
            AMOUNT_REASON,
            SCALE_REASON,
            "verified_prior_consolidated_line",
        }:
            return None
        measure = next((entry for entry in METRICS.values() if entry[0] == focus.metric), None)
    if not measure:
        return None
    metric, labels = measure
    ticker = focus.tickers[0]
    catalog = store.catalog()
    if catalog.mentions(request.question) - {ticker}:
        return None
    evidence = rehydrate(snapshot, request, store) or {}
    matching = {
        c: e
        for c, e in evidence.items()
        if e["document_id"] in prior.result.report_document_ids
        and e["ticker"] == ticker
        and e["fiscal_year"] == year
        and e["document_id"] in catalog.by_id
    }
    ids = {e["document_id"] for e in matching.values()}
    if len(ids) != 1:
        return None
    doc = catalog.by_id[next(iter(ids))]
    if doc.form != "10-K":
        return None
    found = source_statement(
        store, doc, matching, snapshot, catalog, labels, allow_lookup=not scale
    )
    if not found:
        return None
    match, item, pin = found
    citation = match[0]
    if item is None:
        pinned = rehydrate_citations({citation: pin}, request, store)
        if not pinned:
            return None
        item = pinned[citation]
    generation = render_consolidated_line(match, metric)
    unit = generation["source_value"]["unit"]
    if scale:
        generation, unit = rescale_generation(generation, match, metric, scale)
    result = TurnResult(
        outcome="answered",
        answer=generation["answer"],
        route="reuse_evidence",
        reason=SCALE_REASON if scale else AMOUNT_REASON,
        resolved_question=request.question,
        report_document_ids=[doc.id],
        source_turn_ids=[prior.id],
        resolved_intent=ResolvedIntent(
            question=request.question,
            tickers=[ticker],
            fact_years=[year],
            metric=metric,
            unit=unit,
            business_scope="公司合并",
            history_source_turn_ids=[prior.id],
        ),
        presentation=PresentationSnapshot(
            as_of=request.as_of,
            statements=[generation["answer"]],
            citations={citation: pin},
        ),
        citation_map={citation: {"source_turn_id": prior.id, "document_id": doc.id}},
        pending_action="clear",
        prompt_id=VERSION,
    )
    return (
        result,
        {**item, "citation": citation},
        {
            **generation,
            "prompt_version": VERSION,
            "source": "src/finrag/agent/consolidated_followup.py",
        },
    )


def rescale_generation(generation, match, metric, target):
    citation, filing, _, amount, source_scale, named_usd, _ = match
    with localcontext() as context:
        context.prec = 38
        converted = amount * POWERS[source_scale] / POWERS[target]
    unit = target + ("美元" if named_usd else "（沿用原表 $ 口径）")
    text = (
        f"{filing.ticker} FY{filing.fiscal_year}（截至 {filing.period_end}）{metric}"
        f"换算为 **{converted:,f} {unit}**[{citation}]。"
    )
    sections = generation["structured_answer"]["sections"]
    sections[0]["answer"] = text
    generation["answer"] = text
    generation["conversion"] = {
        "source_amount": str(amount),
        "source_scale": source_scale,
        "target_amount": str(converted),
        "target_scale": target,
        "currency": "USD" if named_usd else "printed_dollar",
    }
    return generation, unit
