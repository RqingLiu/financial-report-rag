"""Explain a proposed company-only market-share denominator using prior citations."""

import re
from dataclasses import dataclass
from decimal import Decimal

from finrag.agent.presentation import rehydrate
from finrag.agent.state import ResolvedIntent, TurnResult
from finrag.answering.revenue_growth import table_values
from finrag.answering.segment_change import BUSINESS_TRANSLATIONS, MEASURES, annual_business_row
from finrag.core.models import Filing
from finrag.retrieval.context import complete_cited_blocks

COUNTS = {"两": 2, "二": 2, "三": 3, "四": 4, "two": 2, "three": 3, "four": 4}
DENOMINATOR = re.compile(
    r"(?:用|以|把)(?:这|那)?(?P<zh>[两二三四234])\s*家(?:公司)?(?:(?:的)?(?:收入|营收))?"
    r"(?:加起来|加总|合计|之和)(?:来)?(?:当(?:作)?|作(?:为)?|做(?:为)?)分母[，,\s]*"
    r"(?:就)?(?:能|可以|能不能)(?:直接)?(?:给(?:我)?|算(?:出|一下)?|计算)?市场(?:占有率|份额)(?:吗)?[？?。]?"
    r"|can (?:i|we) use (?:the |those |these )?(?P<en>two|three|four|[234]) companies['’]"
    r" combined (?:revenue|sales) as (?:the |a )?denominator for market share[?.]?",
    re.IGNORECASE,
)
SEGMENT_CAPTION = re.compile(
    r"\b(?:net revenue|net sales|revenues?)\b.{0,220}\bby (?:reportable )?segment\b", re.IGNORECASE
)
VERSION = "market-share-source-boundary-v1"


@dataclass(frozen=True)
class DisclosedRow:
    filing: Filing
    citation: str
    basis: str
    amount: Decimal
    unit: tuple[str, str]


def proposed_denominator(question):
    match = DENOMINATOR.fullmatch(question.strip())
    if not match:
        return None
    value = (match["zh"] or match["en"]).casefold()
    return int(value) if value.isdecimal() else COUNTS[value]


def identify_disclosures(evidence, catalog, read_blocks, label):
    rows = {}
    for citation, blocks in complete_cited_blocks(evidence.values(), read_blocks).items():
        ordered = {b.ordinal: b for b in blocks.values()}
        for block in ordered.values():
            if block.kind != "table" or block.section not in {"Item 8", "Item 15"}:
                continue
            doc = catalog.by_id[block.document_id]
            preceding = ordered.get(block.ordinal - 1)
            caption = preceding.text if preceding and preceding.section == block.section else ""
            if row := table_values(block, caption, doc, label, citation):
                receipt = DisclosedRow(
                    doc, citation, row.basis, row.data[doc.fiscal_year][1], row.unit
                )
            elif any(
                note.section == block.section
                and note.kind in {"text", "heading"}
                and 1 <= block.ordinal - note.ordinal <= 3
                and SEGMENT_CAPTION.search(note.text)
                for note in ordered.values()
            ) and (
                segment := annual_business_row(block.text, doc.period_end, label, MEASURES[0][1])
            ):
                receipt = DisclosedRow(
                    doc, citation, "segment", segment.amounts[0], (segment.scale, segment.currency)
                )
            else:
                continue
            rows.setdefault(doc.ticker, []).append(receipt)
    return rows


def market_share_boundary(prepared, store):
    request, context, prior = (
        prepared.request,
        prepared.planning_context,
        prepared.presentation_prior,
    )
    count = proposed_denominator(request.question)
    focus = context.latest_focus if context else None
    if (
        not count
        or not focus
        or not prior
        or prior.id != context.latest_focus_turn_id
        or prior.result is None
        or prior.result.outcome != "answered"
        or prior.result.error_code
        or context.pending_clarification
        or context.comparison_status != "inactive"
        or len(set(focus.tickers)) != count
        or not focus.fact_years
        or not focus.business_scope
        or not MEASURES[0][0].fullmatch((focus.metric or "").strip())
        or not (snapshot := prior.result.presentation)
    ):
        return None
    catalog = store.catalog()
    raw = rehydrate(snapshot, request, store) or {}
    evidence = {
        key: {**item, "citation": key}
        for key, item in raw.items()
        if item["document_id"] in prior.result.report_document_ids
        and item["ticker"] in focus.tickers
        and item["fiscal_year"] in focus.fact_years
        and catalog.by_id.get(item["document_id"])
        and catalog.by_id[item["document_id"]].form in {"10-K", "10-K/A"}
    }
    scope = focus.business_scope.strip()
    base_label = re.sub(r"(?:业务|终端市场|产品线|分部)$", "", scope).strip()
    if not base_label:
        return None
    label = BUSINESS_TRANSLATIONS.get(base_label, base_label)
    candidates = identify_disclosures(evidence, catalog, store.block_payloads, label)
    if set(candidates) != set(focus.tickers):
        return None
    selected = []
    for ticker in focus.tickers:
        matches = candidates[ticker]
        identities = {
            (m.filing.fiscal_year, m.filing.period_end, m.basis, m.amount, m.unit) for m in matches
        }
        if len(identities) != 1:
            return None
        selected.append(next((m for m in matches if m.filing.form == "10-K"), matches[0]))
    if {m.filing.fiscal_year for m in selected} != set(focus.fact_years):
        return None
    return render_boundary(request, prior.id, focus, label, selected, evidence)


BASIS = {
    "segment": ("报告分部收入", "reportable-segment revenue"),
    "end_market": ("终端市场收入", "end-market revenue"),
    "product": ("产品口径收入", "product revenue"),
}
MIXED_PRODUCT_NOTE = re.compile(
    r"\bnet revenue\b.{0,450}\bprocessors?\b.{0,80}\b(?:GPUs?|accelerators?)\b", re.IGNORECASE
)


def render_boundary(request, source_turn, focus, label, selected, evidence):
    is_zh = bool(re.search(r"[\u3400-\u9fff]", request.question))
    citations = [row.citation for row in selected]
    different_periods = len({row.filing.period_end for row in selected}) > 1
    different_bases = len({row.basis for row in selected}) > 1
    if is_zh:
        bases = "，".join(
            f"{r.filing.ticker} FY{r.filing.fiscal_year}（截至 {r.filing.period_end}）为{BASIS[r.basis][0]}[{r.citation}]"
            for r in selected
        )
        answer = (
            f"不能直接算。相加只得到这几家披露收入的合计，现有证据无法证明它覆盖全市场。{bases}。"
        )
        if different_bases and different_periods:
            answer += "这些数字的业务范围和财年期间都不同。"
        elif different_bases:
            answer += "这些数字的业务范围不同。"
        elif different_periods:
            answer += "这些数字的财年期间不同。"
        report_ids = {x.filing.id for x in selected}
        for cite, item in evidence.items():
            if item["document_id"] in report_ids and any(
                label.casefold() in line.casefold() and MIXED_PRODUCT_NOTE.search(line)
                for line in item["text"].splitlines()
            ):
                citations.append(cite)
                answer += f"年报讨论这项收入时同时提到处理器和 GPU[{cite}]，这些汇总金额无法分离同口径的单一产品收入，例如 AI GPU 收入。"
                break
        answer += "这些金额可用于并排比较披露收入。计算市场份额需要同一产品范围和期间的公司收入与全市场总额。"
        metric = "市场占有率"
    else:
        bases = ", ".join(
            f"{r.filing.ticker} reports {BASIS[r.basis][1]} for FY{r.filing.fiscal_year} "
            f"(ended {r.filing.period_end}) [{r.citation}]"
            for r in selected
        )
        answer = (
            "No. The sum covers the companies’ disclosed revenues. These figures do not establish "
            f"coverage of the entire market. {bases}. "
        )
        if different_bases or different_periods:
            answer += (
                "The disclosures differ in "
                + (
                    "business coverage and fiscal periods"
                    if different_bases and different_periods
                    else "business coverage"
                    if different_bases
                    else "fiscal periods"
                )
                + ". "
            )
        answer += "These numbers can be compared as disclosures. A market share needs comparable company revenue and a market-wide total for the same product and period."
        metric = "market share"
    citations = list(dict.fromkeys(citations))
    docs = list(dict.fromkeys(evidence[key]["document_id"] for key in citations))
    result = TurnResult(
        outcome="insufficient_evidence",
        answer=answer,
        route="reuse_evidence",
        reason="company_sum_does_not_establish_market_denominator",
        resolved_question=request.question,
        report_document_ids=docs,
        resolved_intent=ResolvedIntent(
            question=request.question,
            tickers=focus.tickers,
            fact_years=focus.fact_years,
            metric=metric,
            business_scope=focus.business_scope,
            history_source_turn_ids=[source_turn],
        ),
        source_turn_ids=[source_turn],
        pending_action="clear",
        prompt_id=VERSION,
        citation_map={
            key: {
                "source_turn_id": source_turn,
                "previous_id": key,
                "document_id": evidence[key]["document_id"],
            }
            for key in citations
        },
    )
    return result, [evidence[key] for key in citations]
