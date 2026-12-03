"""Answer a same-segment attribution follow-up using filed comparative narratives."""

import re
from decimal import ROUND_HALF_UP, Decimal

from finrag.agent.presentation import rehydrate, rehydrate_citations
from finrag.agent.published_segment import MARGIN_REASON, finalize
from finrag.agent.state import PresentationSpan
from finrag.answering.segment_margin import verified_segment_margin
from finrag.core.models import Block

REASON = "verified_segment_margin_attribution"
VERSION = "verified-segment-margin-attribution-v1"
ZH = re.compile(
    r"(?:公司|管理层)(?:是)?(?:怎么|如何)解释(?:的)?[？?。，,]\s*"
    r"(?:能不能|能|可不可以|可以)把(?:这|那)\s*(?P<points>\d{1,4}(?:\.\d{1,4})?)\s*"
    r"(?:个点|个百分点)(?:都|全部)(?:归给|归因于|算作)\s*"
    r"(?P<product>[A-Za-z][A-Za-z0-9 &-]{0,32}?)\s*(?:吗)?[？?。]?",
    re.IGNORECASE,
)
EN = re.compile(
    r"(?:how did (?:the company|management) explain (?:it|the change)\?)\s*"
    r"(?:can|could) (?:we|you) (?:attribute|ascribe) (?:all(?: of)? (?:the )?)?"
    r"(?P<points>\d{1,4}(?:\.\d{1,4})?)\s*(?:percentage points|pp) to "
    r"(?P<product>[A-Za-z][A-Za-z0-9 &-]{0,32}?)[?.]?",
    re.IGNORECASE,
)
DRIVER = re.compile(
    r"\b(?:primarily|mainly) driven by (?P<cause>[^.;]+?)(?=,\s*partially offset by\b|[.;]|$)",
    re.IGNORECASE,
)
OFFSET = re.compile(r"\bpartially offset by (?P<cost>[^.;]+)", re.IGNORECASE)


def attribution_question(text):
    return ZH.fullmatch(text.strip()) or EN.fullmatch(text.strip())


def select_narratives(rows, document_id, label, years, product):
    """Find a unique comparative driver for each measure and a segment definition."""
    current, prior = years
    period = re.compile(rf"\bfrom (?:FY\s*)?{prior} to (?:FY\s*)?{current}\b", re.IGNORECASE)
    anchor = re.escape(label) + r"\s+"
    income = re.compile(anchor + r"operating (?:income|profit)\b", re.IGNORECASE)
    revenue = re.compile(anchor + r"(?:net sales|revenues?)\b", re.IGNORECASE)
    scope = re.compile(anchor + r"(?:segment\s+)?(?:includes|consists of|comprises)\b", re.IGNORECASE)
    exact_product = re.compile(rf"(?<!\w){re.escape(product)}(?!\w)", re.IGNORECASE)
    matches = {"E2": {}, "E3": {}, "E4": {}}
    for row in rows:
        block = Block.model_validate(row["payload"])
        if block.document_id != document_id or block.kind != "text" or len(block.text) > 700:
            continue
        body = block.text.lstrip(" •")
        first_sentence = re.split(r"\.(?=\s|$)", body, maxsplit=1)[0]
        if block.section == "Item 7" and period.search(first_sentence):
            offset, driver = OFFSET.search(body), DRIVER.search(body)
            if income.match(body) and driver and offset and driver.end() < offset.start():
                matches["E2"][body] = block
            if revenue.match(body) and driver:
                matches["E3"][body] = block
        if block.section == "Item 8" and scope.match(body):
            matches["E4"][body] = block
    if any(len(options) != 1 for options in matches.values()):
        return None
    result = {cite: next(iter(options.values())) for cite, options in matches.items()}
    # An explicitly discussed product may have a separate contribution or a different boundary.
    return None if any(exact_product.search(block.text) for block in result.values()) else result


def render(label, product, points, blocks, english):
    op = blocks["E2"].text
    driver = DRIVER.search(op)["cause"]
    cost = OFFSET.search(op)["cost"]
    revenue_driver = DRIVER.search(blocks["E3"].text)["cause"]
    definition = blocks["E4"].text.lstrip(" •")
    if english:
        return (
            f"The filing does not support attributing all {points} percentage points to {product}. "
            f"The change is for the whole {label} segment [E1]. Management cites {driver}, "
            f"partly offset by {cost} [E2]. For revenue it cites {revenue_driver} [E3]. "
            f"The filing defines the segment this way [E4]: “{definition}” "
            f"These disclosures do not quantify the separate contribution of {product}."
        )
    return (
        f"不能把 **{points} 个百分点**都归给 {product}。这是整个 {label} 分部的经营利润率变化[E1]。\n\n"
        f"- **经营利润。** 管理层列出的主要驱动是 “{driver}”，"
        f"部分被 “{cost}” 抵消[E2]。\n"
        f"- **分部收入。** 年报披露的主要驱动是 “{revenue_driver}”[E3]。\n"
        f"- **归因边界。** 年报对分部的定义为 “{definition}”[E4]。"
        f"这些披露没有量化 {product} 单独贡献的百分点。"
    )


def follow_attribution(prepared, store):
    request, context, previous = (
        prepared.request, prepared.planning_context, prepared.presentation_prior
    )
    match = attribution_question(request.question)
    if (
        not match or not context or not previous or previous.id != context.latest_focus_turn_id
        or context.pending_clarification or context.comparison_status != "inactive"
        or not (prior := previous.result) or prior.outcome != "answered" or prior.error_code
        or prior.reason not in {MARGIN_REASON, "verified_prior_segment_margin"}
        or not (focus := context.latest_focus) or focus != prior.resolved_intent
        or not focus.business_scope or len(focus.tickers) != 1 or len(focus.fact_years) != 2
        or not prior.presentation or set(prior.presentation.citations) != {"E1"}
    ):
        return None
    current, earlier = sorted(focus.fact_years, reverse=True)
    if current - earlier != 1:
        return None
    catalog = store.catalog()
    owners = catalog.business_mentions(focus.business_scope, request.as_of, include_excluded=True)
    if len(owners) != 1 or list(owners.values()) != focus.tickers:
        return None
    label = next(iter(owners))
    pin = prior.presentation.citations["E1"]
    if prior.report_document_ids != [pin.document_id] or not (filing := catalog.by_id.get(pin.document_id)):
        return None
    if filing.fiscal_year != current or filing.form != "10-K":
        return None
    if not (rehydrated := rehydrate(prior.presentation, request, store)):
        return None
    evidence = {"citation": "E1", **rehydrated["E1"]}
    checked = verified_segment_margin(
        {
            "segment_margin_reference": label,
            "plan": {"needs": [{"id": "n1"}], "as_of": str(request.as_of)},
            "conversation_resolution": {"intent": focus.model_dump(mode="json")},
            "runtime_evidence": [evidence],
        },
        store.block_payloads,
    )
    if not checked:
        return None
    audit = checked["arithmetic_audit"]
    change = Decimal(audit["results"][-1]["value"])
    points = Decimal(match["points"])
    if not points or abs(change).quantize(Decimal(".01"), rounding=ROUND_HALF_UP) != points:
        return None
    product = match["product"].strip()
    blocks = select_narratives(
        store.source_segment_narratives(filing.id, label),
        filing.id, label, (current, earlier), product,
    )
    if not blocks:
        return None
    pins = {
        cite: pin.model_copy(update={
            "chunk_id": block.id,
            "spans": [PresentationSpan(block_id=block.id, start=block.start, end=block.end)],
        })
        for cite, block in blocks.items()
    }
    if not (narratives := rehydrate_citations(pins, request, store)):
        return None
    intent = focus.model_copy(update={
        "question": request.question,
        "metric": "分部经营利润率变化归因",
        "history_source_turn_ids": [previous.id],
    })
    return finalize(
        request, intent, REASON, render(label, product, match["points"], blocks, match.re is EN),
        [evidence, *({"citation": cite, **item} for cite, item in narratives.items())],
        {"E1": pin, **pins}, previous.id, audit=audit, version=VERSION,
        source="src/finrag/agent/segment_attribution.py",
    )
