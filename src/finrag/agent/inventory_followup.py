"""Explain what two verified annual inventory observations can establish."""

import re

from finrag.agent.cash_flow_followup import permitted
from finrag.agent.presentation import rehydrate, rehydrate_citations
from finrag.agent.published_segment import finalize
from finrag.agent.state import PresentationCitation, PresentationSpan
from finrag.answering.inventory_bridge import (
    AMOUNT_REQUEST,
    ATTRIBUTION_REQUEST,
    CONSOLIDATED,
    GROSS_AMOUNT,
    calculate_bridge,
    source_parts,
)
from finrag.answering.inventory_bridge import (
    VERSION as BRIDGE_VERSION,
)
from finrag.answering.inventory_days import METRIC, VERSION, inventory_days
from finrag.answering.statement_lookup import STATEMENT_TITLES
from finrag.core.models import Block

BOUNDARY_VERSION = "annual-inventory-quarter-boundary-v1"
QUARTER = re.compile(
    r"(?:(?:那|所以)[，,\s]*)?(?:能看出|能确定|能判断)(?:是)?(?:从)?(?:哪个|哪一)季度"
    r"(?:开始)?(?:拐头|转向|出现拐点)(?:的)?(?:吗|么)?[？?。]\s*"
    r"(?:就|只)(?:看|用)(?:手头|现有|这些|两份)?年报[？?。]?"
    r"|(?:can (?:we|you) (?:tell|identify) )?(?:which quarter|when) (?:it|inventory days) "
    r"(?:turned|changed direction)\??\s*(?:use |using )?only (?:these|the available|the) "
    r"annual reports[?.]?",
    re.IGNORECASE,
)


def quarter_question(question):
    return QUARTER.fullmatch(question.strip())


def bridge_question(question):
    return AMOUNT_REQUEST.fullmatch(question.strip()) or ATTRIBUTION_REQUEST.fullmatch(question.strip())


def inventory_bridge_followup(prepared, store):
    """Bind an accounting follow-up to its verified annual basis before model planning."""
    request, context = prepared.request, prepared.planning_context
    question = request.question.strip()
    attribution = bool(ATTRIBUTION_REQUEST.fullmatch(question))
    if not attribution and not AMOUNT_REQUEST.fullmatch(question):
        return None
    if not context or context.pending_clarification or context.comparison_status != "inactive":
        return None
    focus = context.latest_focus
    if (
        not focus or len(focus.tickers) != 1 or len(focus.fact_years) != 2
        or not CONSOLIDATED.fullmatch(focus.business_scope or "") or not context.recent_users
        or context.latest_focus_turn_id != context.recent_users[-1].turn_id
    ):
        return None
    previous = next((turn for turn in prepared.recent_turns if turn.id == context.latest_focus_turn_id), None)
    if not previous or not previous.result or previous.result.error_code:
        return None
    result = previous.result
    if attribution:
        if result.prompt_id != BRIDGE_VERSION or result.outcome != "answered":
            return None
    elif not GROSS_AMOUNT.fullmatch(focus.metric or ""):
        return None
    years = sorted(focus.fact_years, reverse=True)
    if years[0] - years[1] != 1:
        return None
    catalog = store.catalog()
    versions = [
        f for f in catalog.by_company_year.get((focus.tickers[0], years[0]), ())
        if f.filed_at <= str(request.as_of) and f.form in {"10-K", "10-K/A"} and permitted(f, request)
    ]
    if len(versions) != 1 or versions[0].form != "10-K":
        return None
    doc = versions[0]
    if doc.id not in result.report_document_ids or not (publication := store.publication(doc.id)):
        return None
    blocks = {
        b.id: b for records in (
            store.source_inventory_bridge_blocks(doc.id), store.source_statement_blocks(doc.id, STATEMENT_TITLES),
        ) for row in records if (b := Block.model_validate(row["payload"])).document_id == doc.id
    }
    if any(not b.text or len(b.text) > 16000 for b in blocks.values()):
        return None
    # All spans come from this published filing. Rehydrate rechecks cutoff, scope and locator.
    pins = {
        f"E{i}": PresentationCitation(
            document_id=doc.id, document_hash=doc.sha256, publication_id=publication["signature"],
            chunk_id=b.id, spans=[PresentationSpan(block_id=b.id, start=b.start, end=b.end)],
        ) for i, b in enumerate(blocks.values(), 1)
    }
    if not pins or not (evidence := rehydrate_citations(pins, request, store)):
        return None
    mapped = {cite: {pin.chunk_id: blocks[pin.chunk_id]} for cite, pin in pins.items()}
    if not (parts := source_parts(mapped, doc, years)):
        return None
    cited = [{"citation": key, **item} for key, item in evidence.items()]
    answer = calculate_bridge({"plan": {"needs": [{"id": "n1"}]}, "runtime_evidence": cited},
                              years, parts, attribution)
    if not answer:
        return None
    used = answer["structured_answer"]["sections"][0]["citations"]
    intent = focus.model_copy(update={
        "question": request.question, "metric": "inventory_valuation_effect",
        "formula": "gross_profit_change_minus_inventory_effect_change" if attribution else "change_in_net_inventory_effect",
        "unit": f"printed_dollar_{parts[0][2]}",
        "history_source_turn_ids": [previous.id],
    })
    return finalize(
        request, intent, "verified_inventory_valuation_bridge", answer["answer"],
        [item for item in cited if item["citation"] in used], {key: pins[key] for key in used},
        previous.id, audit=answer["arithmetic_audit"], version=BRIDGE_VERSION,
        source="src/finrag/agent/inventory_followup.py",
    )


def inventory_quarter_boundary(prepared, store):
    request, context, previous = prepared.request, prepared.planning_context, prepared.presentation_prior
    if (
        not quarter_question(request.question) or not context or not previous
        or previous.id != context.latest_focus_turn_id or context.pending_clarification
        or context.comparison_status != "inactive" or not (prior := previous.result)
        or prior.error_code or prior.outcome != "answered" or prior.prompt_id != VERSION
        or not prior.presentation or not (focus := context.latest_focus)
        or focus != prior.resolved_intent or len(focus.tickers) != 1
        or not METRIC.fullmatch(focus.metric or "") or len(focus.fact_years) != 2
    ):
        return None
    years = sorted(focus.fact_years)
    if years[1] - years[0] != 1 or not (admitted := rehydrate(prior.presentation, request, store)):
        return None
    filing_ids = {item["document_id"] for item in admitted.values()}
    catalog = store.catalog()
    filings = {
        key: filing for key in filing_ids if (filing := catalog.by_id.get(key))
        and filing.form == "10-K" and filing.ticker == focus.tickers[0] and filing.fiscal_year in years
    }
    if set(filings) != filing_ids or len(filings) != 2:
        return None
    evidence = [{"citation": key, **item} for key, item in admitted.items()]
    if not (rows := inventory_days(evidence, filings, store.block_payloads, years)):
        return None
    citations = list(dict.fromkeys(cite for row in rows for cite in row["citations"]))
    refs = "".join(f"[{key}]" for key in citations)
    if request.question.isascii():
        text = (
            f"The FY{years[0]} and FY{years[1]} comparisons use annual closing balances and annual "
            f"cost of goods sold {refs}. These observations cannot locate a quarterly turning point. "
            "That requires consecutive quarter-end inventory balances, the corresponding quarterly cost "
            "of goods sold and actual day counts on the same basis."
        )
    else:
        text = (
            f"仅用前面核对的年度数据，无法定位季度拐点。FY{years[0]} 和 FY{years[1]} 的周转天数"
            f"只使用年度期初、期末库存和全年营业成本{refs}。要定位拐点，需要连续季度的期初、期末库存、"
            "同期营业成本和实际天数，并保持相同的合并口径。"
        )
    intent = focus.model_copy(update={
        "question": request.question, "history_source_turn_ids": [previous.id],
    })
    pins = {key: prior.presentation.citations[key] for key in citations}
    return finalize(
        request, intent, "annual_inventory_data_cannot_locate_quarter", text,
        [item for item in evidence if item["citation"] in pins], pins, previous.id,
        version=BOUNDARY_VERSION, source="src/finrag/agent/inventory_followup.py",
        outcome="insufficient_evidence",
    )
