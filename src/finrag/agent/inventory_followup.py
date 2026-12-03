"""Explain what two verified annual inventory observations can establish."""

import re

from finrag.agent.presentation import rehydrate
from finrag.agent.published_segment import finalize
from finrag.answering.inventory_days import METRIC, VERSION, inventory_days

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
