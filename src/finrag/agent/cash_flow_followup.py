"""Preserve a user's cash-flow formula through additive and consented comparisons."""

import re
from dataclasses import dataclass

from finrag.agent.planner import ConfirmedContext
from finrag.agent.presentation import rehydrate, rehydrate_citations
from finrag.agent.published_segment import finalize
from finrag.agent.state import (
    PresentationCitation,
    PresentationSnapshot,
    PresentationSpan,
    ResolvedIntent,
)
from finrag.answering.cash_flow import TITLES, CashFlow, filed_cash_flow
from finrag.answering.statement_lookup import SCALES
from finrag.core.models import Block, Filing
from finrag.retrieval.context import complete_cited_blocks

VERSION = "verified-cash-flow-basis-v1"
PARTIAL_VERSION = "verified-cash-flow-missing-ppe-v1"
APPROVAL_VERSION = "verified-cash-flow-combined-capex-v1"
ENTITY = r"(?P<company>[A-Za-z0-9&. \-\u3400-\u9fff]{1,65}?)"
FY = r"FY\s*(?P<year>20\d{2}|\d{2})(?!\d)"
START = re.compile(
    rf"(?:先|请|帮我)?算(?:一下)?\s*{ENTITY}\s*{FY}\s*(?:的)?自由现金流[。.!？，,]\s*"
    r"(?:公式)?(?:用|按)总(?:经营|营运)(?:活动)?现金流(?:量)?(?:减掉|减去|减)"
    r"(?:现金)?(?:购建|购置)固定资产(?:的现金(?:支出)?)?[，,\s]*(?:包括|含|包含)终止经营[。.]?"
    rf"|calculate {ENTITY.replace('company', 'en_company')}\s+{FY.replace('year', 'en_year')}\s+free cash flow[.,]\s*"
    r"use total operating cash flow minus cash purchases of property(?:, plant,?)? and equipment"
    r",?\s+including discontinued operations[.]?",
    re.IGNORECASE,
)
ADD = re.compile(
    rf"{ENTITY}\s*{FY}\s*(?:也|再)?(?:按|用)(?:同一个|同一|相同)(?:公式|口径)(?:再)?加一行[？?。.]?"
    rf"|add (?:a row for )?{ENTITY.replace('company', 'en_company')}\s+{FY.replace('year', 'en_year')}\s+"
    r"(?:using|with) the same (?:formula|basis)[?.]?",
    re.IGNORECASE,
)
APPROVE = re.compile(
    rf"(?:那|那么)?\s*{ENTITY}\s*(?:可以|允许|改成|改)(?:用|采用)?"
    r"(?:合并支出|固定资产(?:和|及)无形资产(?:的)?(?:合并)?支出)[，,。\s]*"
    r"(?:请)?(?:单独标注|单独注明|另行标注)(?:就行|即可)?[。.]?"
    rf"|(?:for\s+)?{ENTITY.replace('company', 'en_company')}\s+(?:can use|use) "
    r"(?:the )?combined (?:purchases|spending)(?: for property and equipment and intangible assets)?"
    r" and (?:label|mark) it separately[.]?",
    re.IGNORECASE,
)
ONLY_MDA = re.compile(
    r"\bsolely for the purpose of correcting\b.{1,280}\bmanagement[’']s discussion and analysis\b",
    re.IGNORECASE | re.DOTALL,
)
NO_OTHER_CHANGES = re.compile(
    r"does not amend, update or change any other items or disclosures contained in the original filing",
    re.IGNORECASE,
)
ACCOUNTING_CHANGE = re.compile(r"\b(?:restatement|cash flows?|cash statements?)\b", re.IGNORECASE)


@dataclass(frozen=True)
class FlowRow:
    filing: Filing
    amounts: CashFlow
    pin: PresentationCitation


def flow_request(text):
    for kind, pattern in (("initial", START), ("add", ADD), ("approve", APPROVE)):
        if match := pattern.fullmatch(text.strip()):
            raw = match.groupdict()
            year = raw.get("year") or raw.get("en_year")
            return (
                kind, (raw["company"] or raw.get("en_company")).strip(),
                int(year) + (2000 if len(year) == 2 else 0) if year else None,
                bool(raw.get("en_company")),
            )
    return None


def permitted(doc, request):
    scope = ConfirmedContext.model_validate(request.confirmed_context or {})
    companies = {c.ticker: c.report_years for c in scope.companies or []}
    if scope.ticker:
        companies[scope.ticker] = scope.report_years or []
    years = companies.get(doc.ticker) if companies else scope.report_years
    return (
        doc.ticker not in scope.excluded_tickers and (not companies or doc.ticker in companies)
        and (not years or doc.fiscal_year in years)
        and (not scope.report_document_id or scope.report_document_id == doc.id)
    )


def eligible_filing(store, catalog, request, ticker, year):
    versions = [
        d for d in catalog.by_company_year.get((ticker, year), ())
        if d.filed_at <= str(request.as_of) and d.form in {"10-K", "10-K/A"}
    ]
    originals = [d for d in versions if d.form == "10-K"]
    if len(originals) != 1 or len(versions) > 3:
        return None
    doc = originals[0]
    if not permitted(doc, request) or not doc.sha256:
        return None
    for amendment in versions:
        if amendment == doc:
            continue
        if amendment.amends_document_id != doc.id or amendment.period_end != doc.period_end:
            return None
        notes = [Block.model_validate(r["payload"]) for r in store.source_amendment_notes(amendment.id)]
        body = "\n".join(b.text for b in notes if b.document_id == amendment.id)
        if not ONLY_MDA.search(body) or not NO_OTHER_CHANGES.search(body) or ACCOUNTING_CHANGE.search(body):
            return None
    return doc


def new_flow_row(store, doc):
    publication = store.publication(doc.id)
    blocks = [Block.model_validate(r["payload"]) for r in store.source_statement_blocks(doc.id, TITLES)]
    if not publication or not (found := filed_cash_flow(blocks, doc)):
        return None
    amounts, chosen = found
    reference = PresentationCitation(
        document_id=doc.id, document_hash=doc.sha256, publication_id=publication["signature"],
        chunk_id=chosen[-1].id,
        spans=[PresentationSpan(block_id=b.id, start=b.start, end=b.end) for b in chosen],
    )
    return FlowRow(doc, amounts, reference)


def prior_rows(prepared, store, catalog):
    prior = prepared.presentation_prior
    result = prior.result if prior else None
    if (
        not prior or prior.id != prepared.planning_context.latest_focus_turn_id
        or not result or result.error_code or result.prompt_id not in {VERSION, PARTIAL_VERSION}
        or not result.presentation or not (items := rehydrate(result.presentation, prepared.request, store))
        or not 1 <= len(items) <= 4
    ):
        return []
    cited = [{"citation": key, **e} for key, e in items.items()]
    blocks = complete_cited_blocks(cited, store.block_payloads)
    rows = []
    for key, verified in blocks.items():
        pin = result.presentation.citations[key]
        doc = catalog.by_id.get(pin.document_id)
        if (
            not doc or eligible_filing(store, catalog, prepared.request, doc.ticker, doc.fiscal_year) != doc
            or not (found := filed_cash_flow(verified.values(), doc))
        ):
            return []
        rows.append(FlowRow(doc, found[0], pin))
    return rows


def cash_flow_followup(prepared, store):
    request, context = prepared.request, prepared.planning_context
    parsed = flow_request(request.question)
    if not parsed or not context or context.comparison_status != "inactive" or context.pending_clarification:
        return None
    action, mention, year, english = parsed
    catalog = store.catalog()
    issuers = catalog.mentions(mention)
    if len(issuers) != 1:
        return None
    ticker = next(iter(issuers))
    issuer = catalog.companies[ticker]
    if mention.casefold() not in {name.casefold() for name in (ticker, issuer["name"], *issuer["aliases"])}:
        return None
    if action == "initial":
        doc = eligible_filing(store, catalog, request, ticker, year)
        row = new_flow_row(store, doc) if doc else None
        if not row:
            return None
        return deliver(request, store, [row], None, None, english)
    if not (rows := prior_rows(prepared, store, catalog)):
        return None
    previous = prepared.presentation_prior.id
    if action == "approve":
        suitable = [p.filing.id for p in rows if p.filing.ticker == ticker and p.amounts.category == "combined"]
        if len(suitable) != 1:
            return None
        return deliver(request, store, rows, suitable[0], previous, english)
    if len(rows) >= 4 or any((r.filing.ticker, r.filing.fiscal_year) == (ticker, year) for r in rows):
        return None
    doc = eligible_filing(store, catalog, request, ticker, year)
    row = new_flow_row(store, doc) if doc else None
    return deliver(request, store, [*rows, row], None, previous, english) if row else None


def deliver(request, store, rows, approved, prior_id, english):
    pins = {f"E{i}": row.pin for i, row in enumerate(rows, 1)}
    if not (rehydrated := rehydrate_citations(pins, request, store)):
        return None
    records, rendered, missing = [], [], []
    for citation, row in zip(pins, rows, strict=True):
        doc, values = row.filing, row.amounts
        is_approved = approved == doc.id
        absent = values.category == "combined" and not is_approved
        is_combined = values.category == "combined"
        cost = " − ".join(f"{value:,f}" for value in values.spending)
        deduction = f"{sum(values.spending):,f}"
        unit = values.scale if english else SCALES[values.scale]
        unit = f"{unit} USD" if values.currency == "USD" and english else f"{unit}美元" if values.currency == "USD" else f"{unit} ($)"
        if english:
            basis = "PPE and intangibles, approved for this row" if is_combined else "cash PPE purchases"
            if values.split_spending:
                basis += ", including discontinued operations"
            if absent:
                line = (
                    f"Strict proxy unavailable. Operating cash flow {values.operating:,f} {unit}, "
                    f"combined purchases {deduction} {unit}. The statement does not separately report cash PPE purchases."
                )
            else:
                line = f"{values.operating:,f} − {cost} = {values.value:,f} {unit} ({basis})"
        else:
            basis = "固定资产和无形资产合列，仅本行采用" if is_combined else "仅现金购建固定资产"
            scope = "，含持续及终止经营" if values.split_spending else ""
            if absent:
                line = (
                    f"**严格口径缺项**。经营现金流 {values.operating:,f} {unit}，"
                    f"固定资产和无形资产合列支出 {deduction} {unit}，该表未单列固定资产现金支出"
                )
            else:
                line = f"{values.operating:,f} − {cost} = **{values.value:,f} {unit}**（{basis}{scope}）"
        rendered.append(f"- **{doc.ticker} FY{doc.fiscal_year}** {line}[{citation}]")
        if absent:
            missing.append(f"{doc.ticker} FY{doc.fiscal_year} standalone cash PPE purchases")
        records.append({
            "document_id": doc.id, "report_fy": doc.fiscal_year, "operating_cash_flow": str(values.operating),
            "cash_purchases": [str(v) for v in values.spending],
            "reported_purchase_category": values.category, "combined_authorized": is_approved,
            "value": None if absent else str(values.value), "scale": values.scale,
            "currency": values.currency, "citation": citation,
        })
    statement = "Operating cash flow less the stated cash purchases." if english else "按各行标明的口径，用经营现金流减去现金购建支出。"
    text = statement + "\n\n" + "\n".join(rendered)
    intent = ResolvedIntent(
        question=request.question, tickers=list(dict.fromkeys(row.filing.ticker for row in rows)),
        fact_years=sorted({row.filing.fiscal_year for row in rows}), metric="自由现金流",
        business_scope="公司整体（含终止经营）",
        formula="总经营现金流 − 现金购建固定资产（合列支出须逐行明确批准）",
        history_source_turn_ids=[prior_id] if prior_id else [],
    )
    version = PARTIAL_VERSION if missing else APPROVAL_VERSION if approved else VERSION
    result, evidence, generation = finalize(
        request, intent, "verified_cash_flow_spending_basis", text,
        [{"citation": cite, **value} for cite, value in rehydrated.items()], pins, prior_id,
        version=version, source="src/finrag/agent/cash_flow_followup.py", route="published_cash_flow",
        outcome="partial_answer" if missing else "answered",
        audit={"rows": records, "rejected": [], "verification": "signed annual cash-flow statement and row consent"},
    )
    if missing:
        result.presentation = PresentationSnapshot(as_of=request.as_of, statements=[text], citations=pins)
        generation["structured_answer"]["sections"][0].update(status="partial", missing_evidence=missing)
    if prior_id:
        reused = list(pins) if approved else list(pins)[:-1]
        for citation in reused:
            result.citation_map[citation]["source_turn_id"] = prior_id
    return result, evidence, generation
