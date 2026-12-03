"""Answer an isolated report-period question from eligible published filings."""

import re
from datetime import date

from psycopg import Error

from finrag.agent.presentation import rehydrate
from finrag.agent.state import PresentationSnapshot, ResolvedIntent, TurnResult
from finrag.answering.segment_margin import YEAR_HEADER
from finrag.answering.statement_lookup import column_date

PERIOD_QUESTION = re.compile(
    r"(?:(?:顺带|顺便|再|请)\s*)?(?:帮我\s*)?(?:确认|核对|告诉我)?\s*"
    r"(?:FY\s*(?P<year>20\d{2}|\d{2})\s*(?:的\s*)?)?(?:这份|该份|刚才那份)?"
    r"(?:资料|年报|年度报告|财报|报告期|财年)(?:的(?:财年|报告期))?\s*"
    r"(?:(?:是)?(?:哪天|哪一天|何时|什么时候)\s*(?:结束|截止)(?:的|呢)?"
    r"|(?:结束日|截止日)(?:是)?(?:哪天|哪一天|何时|什么时候))[。？！?.!]?"
    r"|(?:please\s+)?when did (?:that|this|the) (?:annual reporting period|fiscal year) end[?.]?",
    re.IGNORECASE,
)
COVER_DATE = re.compile(r"\bfor the fiscal year ended\s+(.+?)(?:\.|$)", re.IGNORECASE)


def period_question(text):
    return bool(PERIOD_QUESTION.fullmatch(text.strip()))


def in_scope_filings(request, context, catalog):
    match = PERIOD_QUESTION.fullmatch(request.question.strip())
    if not match or context.pending_clarification or context.comparison_status != "inactive":
        return []
    scope = request.confirmed_context or {}
    document = scope.get("report_document_id")
    ids = [document] if document else context.prior_report_ids
    year = match["year"]
    wanted = int(year) + (2000 if len(year) == 2 else 0) if year else None
    allowed = {c["ticker"]: c["report_years"] for c in scope.get("companies") or []}
    if ticker := scope.get("ticker"):
        allowed.setdefault(ticker, scope.get("report_years"))
    excluded = set(scope.get("excluded_tickers", []))
    filings = []
    for key in dict.fromkeys(ids):
        filing = catalog.by_id.get(key)
        if (not filing or filing.form not in {"10-K", "10-K/A"} or filing.filed_at > str(request.as_of)
            or filing.ticker in excluded or (allowed and filing.ticker not in allowed)
            or (wanted and filing.fiscal_year != wanted)):
            continue
        years = allowed.get(filing.ticker) if allowed else scope.get("report_years")
        if years and filing.fiscal_year not in years:
            continue
        try:
            date.fromisoformat(filing.period_end)
        except ValueError:
            continue
        filings.append(filing)
    keys = {(f.ticker, f.fiscal_year, f.period_end) for f in filings}
    return filings if len(keys) == 1 else []


def contains_period_end(text, expected):
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if (match := COVER_DATE.search(line)) and column_date(match[1]) == expected:
            return True
        if YEAR_HEADER.search(line) and index + 1 < len(lines):
            dates = [column_date(value) for value in lines[index + 1].split("|") if value.strip()]
            # Compare the latest dated column, not an incidental prior comparative.
            if dates and all(dates) and max(dates) == expected:
                return True
    return False


def period_end_answer(prepared, store):
    request, context, prior = prepared.request, prepared.planning_context, prepared.presentation_prior
    if context is None or not (filings := in_scope_filings(request, context, store.catalog())):
        return None
    doc = next((f for f in filings if f.form == "10-K"), filings[0])
    report_ids = [f.id for f in filings]
    snapshot = prior.result.presentation if prior else None
    evidence, pins, citation_map = [], {}, {}
    if snapshot:
        try:
            prior_evidence = rehydrate(snapshot, request, store) or {}
        except Error:
            prior_evidence = {}
        for key, item in prior_evidence.items():
            if item["document_id"] in report_ids and contains_period_end(item["text"], date.fromisoformat(doc.period_end)):
                evidence = [{**item, "citation": "E1"}]
                pins = {"E1": snapshot.citations[key]}
                citation_map = {"E1": {"source_turn_id": prior.id, "previous_id": key, "document_id": item["document_id"]}}
                break
    cited = "[E1]" if evidence else f" [SEC 年报]({doc.source_url})"
    answer = f"{doc.ticker} FY{doc.fiscal_year} 的财年结束日为 **{doc.period_end}**{cited}。"
    source_turn = context.latest_focus_turn_id if not (request.confirmed_context or {}).get("report_document_id") else None
    intent = ResolvedIntent(
        question=request.question, tickers=[doc.ticker], fact_years=[doc.fiscal_year],
        metric="财年结束日", history_source_turn_ids=[source_turn] if source_turn else [],
    )
    result = TurnResult(
        outcome="answered", answer=answer, route="filing_metadata", reason="published_report_period_end",
        resolved_question=request.question, resolved_intent=intent, report_document_ids=report_ids,
        source_turn_ids=[source_turn] if source_turn else [], pending_action="clear",
        presentation=PresentationSnapshot(as_of=request.as_of, statements=[answer], citations=pins) if pins else None,
        citation_map=citation_map,
    )
    metadata = {"answer": answer, "source": "published_report_period_end", "document_id": doc.id, "report_document_ids": report_ids,
                "period_end": doc.period_end, "filed_at": doc.filed_at, "source_url": doc.source_url}
    return result, metadata, evidence
