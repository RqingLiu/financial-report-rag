"""Resolve explicit annual lookups at a publication cutoff before planning."""

import re
from dataclasses import dataclass

from finrag.agent.scope import explicit_fiscal_years
from finrag.agent.state import Outcome
from finrag.financial.followup import (
    DATE_LEAD,
    SCOPE,
    names_in,
    report_supports_prior_scope,
    without_issuers,
    without_years,
)
from finrag.financial.tools import ALIASES, Formula, Target, ToolCall

CLAUSES = re.compile(r"[。！？?!；;\n]+|\.(?=\s|$)")
PUBLIC_FILING = re.compile(
    r"^(?:按|以|基于|仅用|只用)\s*(?:(?:到)?(?:此刻|现在|目前|截至今日)\s*)?"
    r"(?:已|可)?公开(?:可)?(?:查到|取得|使用)?(?:的)?\s*(?:SEC\s*)?(?:10-K|年度报告|年报)\s*[，,]\s*"
    r"|^(?:using|based on) (?:the )?(?:currently )?(?:public|published|available) (?:SEC )?(?:10-K|annual report),\s*",
    re.IGNORECASE,
)
PREVIOUS_IF_MISSING = re.compile(
    r"(?:手里|库里)?(?:如果|若)?(?:只|仅)(?:能查到|查到|有)(?:前一年|上一年|上一个财年|上年)"
    r"(?:的(?:数据|数值|年报))?(?:也)?(?:请)?(?:说清楚|说清|说明|给出|给我)(?:该年(?:的)?(?:数值|结果))?"
    r"|(?:if )?only (?:the )?(?:prior|previous) year(?:'s (?:report|figure))? is available,? "
    r"(?:give|show|report|state|say so)(?: (?:it|that|the previous year)(?: value| figure)?)?",
    re.IGNORECASE,
)
SAME_AMOUNT = re.compile(
    r"(?:现在|此时|那)?(?:还能|能|可以|可不可以|能不能)?(?:给我|查到|核实|提供|看)?\s*"
    r"(?:同(?:一(?:个|项)?|样的)(?:指标|数值|金额)|该指标|这项指标)(?:了)?(?:吗|么|呢)?"
    r"|(?:can (?:you|i) (?:now )?(?:get|see|verify) (?:the )?same (?:metric|figure)"
    r"|(?:the )?same (?:metric|figure)(?: now)?)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PublicationLookup:
    task: ToolCall
    report_ids: tuple[str, ...]
    history: tuple[str, ...]
    unavailable_year: int | None = None


def lookup_objective(raw, catalog, as_of):
    """Parse just the annual metric request, separate from an optional prior-year fallback."""
    parts = [part.strip() for part in CLAUSES.split(raw) if part.strip()]
    if not parts or len(parts) > 2 or (len(parts) == 2 and not PREVIOUS_IF_MISSING.fullmatch(parts[1])):
        return None
    objective = PUBLIC_FILING.sub("", parts[0])
    tickers = names_in(objective, catalog, as_of)
    years = explicit_fiscal_years(objective)
    if len(tickers) != 1 or len(years) != 1 or catalog.business_mentions(objective, as_of):
        return None
    stripped = without_years(without_issuers(objective, catalog, as_of))
    metric = next((
        key for key, alias in ALIASES.items() if key not in Formula and re.fullmatch(
            rf"(?:(?:请给我|告诉我|查一下|what (?:is|was)|show me)\s*)?"
            rf"{SCOPE}\s*(?:的\s*)?{alias}(?:\s*(?:是)?(?:多少|什么|呢))?", stripped, re.IGNORECASE,
        )
    ), None)
    if metric is None:
        return None
    return next(iter(tickers)), next(iter(years)), metric, len(parts) == 2


def unavailable_annual_lookup(request, catalog):
    """Decline a single known annual lookup only when no eligible FY or comparison exists."""
    confirmed = request.confirmed_context or {}
    if (request.reading_context or any(confirmed.get(k) for k in (
        "ticker", "companies", "excluded_tickers", "report_years", "report_document_id",
    )) or not confirmed.get("exclude_later_filings", True)
            or catalog.explicit_exclusions(request.question, request.as_of)):
        return None
    objective = lookup_objective(request.question, catalog, request.as_of)
    if not objective or objective[-1]:
        return None
    ticker, year, metric, _ = objective
    eligible = [f.fiscal_year for f in catalog.filings if f.ticker == ticker
                and f.form in {"10-K", "10-K/A"} and f.filed_at <= str(request.as_of)]
    if not eligible or max(eligible) >= year:
        return None
    return ticker, year, metric, max(eligible)


def prior_objective(prepared, turn, catalog, cutoff):
    """A date-only follow-up can inherit the prior user's metric, but must re-read facts."""
    if cutoff.reason != "explicit_date" or not cutoff.source:
        return None
    before, marker, after = prepared.request.question.partition(cutoff.source)
    if not marker or not DATE_LEAD.fullmatch(before.strip()) or not re.match(r"\s*[，,。；;]", after):
        return None
    after = after.strip(" \t，,。；;！？!?")
    years = explicit_fiscal_years(after)
    if len(years) != 1 or not SAME_AMOUNT.fullmatch(without_years(after)):
        return None
    prior = next((
        old for old in prepared.recent_turns if old.conversation_id == turn.conversation_id
        and old.sequence == turn.sequence - 1 and old.status == "completed" and old.result
        and not old.result.error_code and old.result.outcome in {Outcome.ANSWERED, Outcome.PARTIAL}
        and old.input.interaction == "message" and not old.input.scope_patch.clear
        and not (old.input.scope_patch.set.model_fields_set - {"as_of"}) and not old.input.comparison_patch
    ), None)
    if not prior or not (origin := lookup_objective(prior.input.raw_message, catalog, cutoff.effective)):
        return None
    ticker, requested, metric, _ = origin
    intent = prior.result.resolved_intent
    if (
        years != {requested} or not intent or intent.tickers != [ticker] or intent.metric != metric or intent.formula
        or not re.fullmatch(SCOPE, intent.business_scope or "", re.IGNORECASE)
        or not report_supports_prior_scope(prior.result, ticker, {requested, requested - 1}, catalog)
    ):
        return None
    # The old fallback is permission for its own request. This turn asks for the current period.
    return (ticker, requested, metric, False), (prior.id,)


def bind_publication_lookup(prepared, turn, catalog):
    request, cutoff, context = prepared.request, prepared.cutoff, prepared.planning_context
    confirmed = request.confirmed_context or {}
    if (
        not cutoff or cutoff.needs_clarification or turn.input.interaction != "message"
        or turn.input.comparison_patch or turn.input.clarification_id or request.reading_context.strip()
        or turn.input.scope_patch.clear or turn.input.scope_patch.set.model_fields_set - {"as_of"}
        or any(confirmed.get(key) for key in ("ticker", "report_document_id", "report_years", "companies",
                                              "excluded_tickers", "date_precision"))
        or not confirmed.get("exclude_later_filings", True) or not context
        or context.pending_clarification or context.comparison_status != "inactive"
        or catalog.explicit_exclusions(request.question, cutoff.effective)
    ):
        return None

    history = ()
    if followup := prior_objective(prepared, turn, catalog, cutoff):
        objective, history = followup
    else:
        objective = lookup_objective(request.question, catalog, cutoff.effective)
        if not objective or not objective[-1]:
            return None
    ticker, requested, metric, allow_previous = objective
    if allow_previous and any(
        filing.ticker == ticker and filing.fiscal_year > requested and filing.filed_at <= str(cutoff.effective)
        for filing in catalog.filings
    ):
        # A later admitted filing may contain the requested comparative column.
        allow_previous = False
    options = [requested, requested - 1] if allow_previous else [requested]
    for year in options:
        eligible = tuple(sorted(
            filing.id for filing in catalog.by_company_year.get((ticker, year), ())
            if filing.form in {"10-K", "10-K/A"} and filing.filed_at <= str(cutoff.effective)
        ))
        if eligible:
            task = ToolCall(operation="lookup", metric=metric, targets=[Target(ticker=ticker, year=year)])
            return PublicationLookup(task, eligible, history, requested if year != requested else None)
    return None
