"""Bind explicit comparison definitions and commit them without storing fact values."""

import re

from finrag.agent.planner import PlanRejected
from finrag.agent.scope import explicit_fiscal_years
from finrag.agent.state import ComparisonBasis, Outcome, SavedComparison, apply_comparison_patch

ANCHOR = r"(?:基准|基线|参照|baseline|benchmark)"
DIRECTIVE = re.compile(
    rf"(?:^|[，,；;。.!?！？\n])\s*(?:请|先|以后|今后|这次|从现在起)*\s*(?:以|用|拿)"
    rf"(?P<zh>[^，,；;。.!?！？\n]{{1,160}}?)(?:作(?:为)?|做|当(?:作|成)?|为)\s*{ANCHOR}"
    rf"|(?:^|[，,；;。.!?！？\n])\s*(?:please\s+)?(?:use|take|set)\s+"
    rf"(?P<en>[^,;.?!\n]{{1,160}}?)\s+as\s+(?:the\s+|our\s+|a\s+)?{ANCHOR}\b",
    re.IGNORECASE,
)
RESTATED = re.compile(r"重述|restate(?:d|ment)?|recast", re.IGNORECASE)
REPORTED = re.compile(
    r"原(?:始|披露|报告|报表)|未重述|as originally reported|as reported", re.IGNORECASE
)
EARNINGS = re.compile(
    r"利润|盈利|净利|赚多少|赚了多少|\b(?:profit|earnings|operating income|net income)\b",
    re.IGNORECASE,
)


def column_directive(question):
    """Only a positive, unambiguous instruction to remember one reported column."""
    if (re.search(r"不|别|如果|假设|是否|要不要|能否|可以吗|\b(?:if|not|never|could|should)\b", question, re.IGNORECASE)
            or RESTATED.search(question) or len(re.findall(ANCHOR, question, re.IGNORECASE)) != 1):
        return None
    match = re.search(
        rf"(?:^|[，,；;。.!?！？\n])\s*(?:我想|请|先)?(?:把|将)([^，,；;。.!?！？\n]{{1,160}}?)"
        rf"(?:记|存|设|保存|设定)(?:为|作|成)\s*{ANCHOR}(?=\s*[,，。；;.!！]|\s*$)"
        rf"|\b(?:remember|save|set) ([^,;.?!\n]{{1,160}}?) as (?:the |a )?{ANCHOR}\b", question, re.IGNORECASE,
    )
    years = explicit_fiscal_years(match[1] or match[2]) if match else set()
    return next(iter(years)) if len(years) == 1 else None


def requested_comparison(question):
    matches = list(DIRECTIVE.finditer(question))
    if len(matches) != 1 or re.search(
        r"可以吗|行吗|如果|假设|要不要|\b(?:could|should|what if|instead of)\b",
        question,
        re.IGNORECASE,
    ):
        return None
    phrase = matches[0]["zh"] or matches[0]["en"]
    years = explicit_fiscal_years(phrase)
    reported = bool(REPORTED.search(phrase))
    restated = bool(RESTATED.search(phrase)) and "未重述" not in phrase
    if len(years) != 1 or restated == reported:
        return None
    return next(iter(years)), "restated" if restated else "reported"


def has_restatement_candidate(catalog, companies, ticker, year, as_of):
    return any(
        filing.fiscal_year > year
        or (filing.fiscal_year == year and filing.form.upper().endswith("/A"))
        for company in companies
        if company.ticker == ticker
        for doc_id in catalog.documents(company, as_of)
        for filing in (catalog.by_id[doc_id],)
    )


def validated_definition(result, request, context, catalog):
    directive = requested_comparison(request.question)
    if not directive or context.explicit_comparison_patch or result.research.action != "retrieve":
        return None
    year, presentation = directive
    intent, research = result.intent, result.research
    if (
        len(research.companies) != 1
        or len(intent.tickers) != 1
        or year not in intent.fact_years
        or not intent.metric
        or not intent.business_scope
    ):
        raise PlanRejected("comparison_definition_incomplete")
    ticker = intent.tickers[0]
    focus = context.latest_focus
    inherited_subject = (
        focus
        and focus.tickers == [ticker]
        and context.latest_focus_turn_id in intent.history_source_turn_ids
        and focus.business_scope
        and (focus.business_members == intent.business_members if intent.business_members or focus.business_members
             else focus.business_scope.casefold() in intent.business_scope.casefold())
    )
    explicit_subject = (
        catalog.mentions(request.question) == {ticker}
        and (all(name.casefold() in request.question.casefold() for name in intent.business_members)
             if intent.business_members else intent.business_scope.casefold() in request.question.casefold())
    )
    if not (inherited_subject or explicit_subject):
        raise PlanRejected("comparison_definition_subject_unverified")
    if EARNINGS.search(request.question):
        if not EARNINGS.search(intent.metric):
            raise PlanRejected("comparison_definition_profit_metric_required")
    elif intent.metric.casefold() not in request.question.casefold() and not (
        inherited_subject and focus.metric and focus.metric.casefold() == intent.metric.casefold()
    ):
        raise PlanRejected("comparison_definition_metric_unverified")
    if presentation == "restated" and not has_restatement_candidate(
        catalog, research.companies, ticker, year, request.as_of
    ):
        raise PlanRejected("comparison_definition_restatement_source_missing")
    return ComparisonBasis(
        ticker=ticker,
        metric=intent.metric,
        business_scope=intent.business_scope,
        business_members=intent.business_members,
        base_fiscal_year=year,
        presentation=presentation,
        unit=intent.unit,
    )


def comparison_after_turn(previous, turn, result, *, interrupted=False):
    """Shared durable and benchmark commit policy. Definitions contain no monetary values."""
    if (
        interrupted
        or result.error_code
        or result.outcome
        not in {
            Outcome.ANSWERED,
            Outcome.PARTIAL,
            Outcome.RETRIEVED,
            Outcome.INSUFFICIENT,
        }
    ):
        return previous
    patch = turn.input.comparison_patch
    if patch or turn.input.interaction == "topic_switch":
        return apply_comparison_patch(
            previous, patch, turn.id, topic_switch=turn.input.interaction == "topic_switch"
        )
    basis, intent = result.comparison_definition, result.resolved_intent
    if (
        basis
        and intent
        and result.answer.strip()
        and result.outcome in {Outcome.ANSWERED, Outcome.PARTIAL}
        and (
            requested_comparison(turn.input.raw_message) == (basis.base_fiscal_year, basis.presentation)
            or (result.outcome == Outcome.ANSWERED and basis.presentation == "reported"
                and basis.source_document_id and result.report_document_ids == [basis.source_document_id]
                and column_directive(turn.input.raw_message) == basis.base_fiscal_year)
        )
        and intent.tickers == [basis.ticker]
        and intent.metric == basis.metric
        and intent.business_scope == basis.business_scope
        and intent.business_members == basis.business_members
        and basis.base_fiscal_year in intent.fact_years
    ):
        pin = None
        if result.reason == "verified_restated_group_baseline" and result.presentation:
            pins = list(result.presentation.citations.values())
            if len(pins) == 1 and pins[0].document_id == basis.source_document_id:
                pin = pins[0]
        return SavedComparison(basis=basis, confirmed_in_turn_id=turn.id, source_pin=pin)
    return previous
