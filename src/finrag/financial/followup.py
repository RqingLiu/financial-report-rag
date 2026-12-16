"""Compile narrow annual comparisons using verified conversation scope."""

import re
from dataclasses import dataclass

from finrag.agent.scope import FACT_YEAR, alias_spans, explicit_fiscal_years
from finrag.agent.state import Outcome
from finrag.financial.delivery import (
    CASH_PPE_PROXY,
    REPORTED_FCF,
    quoted_metrics,
    verified_history_sources,
)
from finrag.financial.tools import ALIASES, Formula, Target, ToolCall

SCOPE = r"(?:公司)?(?:合并(?:口径)?|consolidated)"
COMPARISON_SLOT = re.compile(
    r"(?:和|与|及|and|vs\.?|versus)?\s*"
    r"(?:(?:谁|哪一家|哪家公司|哪家)(?:的)?\s*(?:那笔钱|这笔钱|这项指标|这个数|金额|数额)?\s*"
    r"(?:更多|较多|更高|较高|更大|较大)"
    r"|which (?:one|company|issuer) (?:is|has) (?:the )?(?:higher|larger)(?: (?:figure|amount))?)",
    re.IGNORECASE,
)
METRIC_CONFIRMATION = re.compile(
    r"^(?:我(?:是)?(?:问|指|说)(?:的)?(?:是)?|指的是|看|按|用|"
    r"i (?:mean|meant)|use)\s*", re.IGNORECASE,
)
SAME_SCOPE = re.compile(
    r"(?:还是|仍是|仍按|同一财年|同年|两家(?:都)?(?:列(?:出|一下)?|给我|比较)|"
    r"都列(?:出|一下)?|仍然比较两家|same (?:fiscal )?year|show both|list both|both issuers)",
    re.IGNORECASE,
)
CURRENT_DELTA = re.compile(
    r"(?:是\s*)?(?:(?:增加|增多|增长|上升|上涨|减少|下降|下滑|变动|变化|多|少)(?:了)?多少|"
    r"同比(?:变动|变化|差额)(?:是多少|多少)?|同比增加多少|"
    r"how much did (?:it )?(?:increase|decrease|change))",
    re.IGNORECASE,
)
DATE_LEAD = re.compile(r"(?:(?:那(?:就)?|请|麻烦|then|now)\s*)?(?:把|将)?", re.IGNORECASE)
FOLLOWUP_LEAD = re.compile(
    r"^(?:那|再|先|请|then\b|now\b)?\s*(?:告诉我|给我|查一下|看一下|tell me|show me|check)?\s*",
    re.IGNORECASE,
)
CLAUSE = re.compile(r"[，,；;。！？?!]")
RESTORE_CASH_BASIS = re.compile(
    r"(?:先|再|请)?(?:用回|回到|沿用|恢复)(?:(?:最开始|最初|原来|之前)(?:用的|那个|的)?)?\s*"
    r"现金(?:购[置建]|购买)(?:固定资产)?(?:的)?(?:原值|原额|总额|毛额)(?:的)?(?:算法|口径|公式)"
    r"|(?:reuse|go back to|restore) (?:the )?(?:original|earlier) gross cash (?:capex|purchase) (?:basis|formula)",
    re.IGNORECASE,
)
USD_BILLIONS_REPLY = re.compile(
    r"(?:用|以|换算成|换算为)十亿美元(?:给我(?:一句话|一个数)|用一句话|只给结果)?(?:就行|即可)?"
    r"|in (?:usd billions|billions of dollars)(?: in one sentence| please)?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ScopedFinancialFollowup:
    task: ToolCall
    history_id: str
    reason: str
    usd_billions: bool = False


def names_in(question, catalog, as_of):
    return catalog.mentions(catalog.issuer_text(question, as_of))


def without_issuers(question, catalog, as_of):
    text = list(question)
    for first, last, *_ in alias_spans(catalog.issuer_text(question, as_of), catalog.companies):
        text[first:last] = " " * (last - first)
    return "".join(text)


def without_years(text):
    return re.sub(r"\s+", " ", FACT_YEAR.sub(" ", text)).strip(" ，,。.!？?、")


def report_supports_prior_scope(prior, ticker, allowed_years, catalog):
    if not prior.disclosure_as_of or not prior.report_document_ids:
        return False
    filings = [catalog.by_id.get(key) for key in prior.report_document_ids]
    return all(
        filing and filing.ticker == ticker and filing.fiscal_year in allowed_years
        and filing.filed_at <= prior.disclosure_as_of.isoformat()
        for filing in filings
    )


def confirmed_comparison(prepared, turn, prior, catalog, as_of):
    context = prepared.planning_context
    pending = context.pending_clarification if context else None
    if (
        pending is None or turn.input.clarification_id != pending.id
        or pending.scope_revision != turn.input.expected_revision
        or pending.originating_turn_id != prior.id or not prior.result.pending
        or prior.result.pending.id != pending.id
        or pending.baseline_options or pending.options or pending.option_patches
        or prior.result.outcome != Outcome.CLARIFY or prior.result.disclosure_as_of != as_of
    ):
        return None
    origin = prior.input.raw_message
    tickers = names_in(origin, catalog, as_of)
    years = explicit_fiscal_years(origin)
    comparison = without_years(CLAUSE.sub(" ", without_issuers(origin, catalog, as_of)))
    if len(tickers) != 2 or len(years) != 1 or not COMPARISON_SLOT.fullmatch(comparison):
        return None
    reply = prepared.request.question
    confirmed_tickers = names_in(reply, catalog, as_of)
    confirmed_years = explicit_fiscal_years(reply)
    if (confirmed_tickers and confirmed_tickers != tickers) or (confirmed_years and confirmed_years != years):
        return None
    clauses = [without_years(part) for part in CLAUSE.split(without_issuers(reply, catalog, as_of))]
    clauses = [part for part in clauses if part]
    if not clauses or any(not SAME_SCOPE.fullmatch(part) for part in clauses[1:]):
        return None
    resolved = METRIC_CONFIRMATION.sub("", clauses[0])
    metric = next((
        key for key, alias in ALIASES.items() if key not in Formula and re.fullmatch(
            rf"{SCOPE}\s*(?:的\s*)?{alias}", resolved, re.IGNORECASE,
        )
    ), None)
    if metric is None:
        return None
    year, = years
    return ScopedFinancialFollowup(ToolCall(
        operation="difference", metric=metric,
        targets=[Target(ticker=ticker, year=year) for ticker in sorted(tickers)],
    ), prior.id, "confirmed_metric_comparison")


def annual_delta(prepared, prior, catalog, as_of):
    resolved = prior.result.resolved_intent
    if (
        prior.result.outcome not in {Outcome.ANSWERED, Outcome.PARTIAL}
        or not resolved or len(resolved.tickers) != 1 or not resolved.metric
        or resolved.formula or not re.fullmatch(SCOPE, resolved.business_scope or "", re.IGNORECASE)
    ):
        return None
    ticker, = resolved.tickers
    origin = prior.input.raw_message
    basis = next((
        (key, alias) for key, alias in ALIASES.items() if key not in Formula
        and (resolved.metric == key or re.fullmatch(alias, resolved.metric, re.IGNORECASE))
        and re.search(alias, origin, re.IGNORECASE)
    ), None)
    if (
        not basis or names_in(origin, catalog, as_of) != {ticker}
        or catalog.business_mentions(origin, as_of)
        or not report_supports_prior_scope(prior.result, ticker, set(resolved.fact_years), catalog)
    ):
        return None
    question = prepared.request.question
    if prepared.cutoff and prepared.cutoff.source:
        before, _, question = question.partition(prepared.cutoff.source)
        if not question or not DATE_LEAD.fullmatch(before.strip()) or not CLAUSE.match(question.lstrip()):
            return None
    years = explicit_fiscal_years(question)
    named = names_in(question, catalog, as_of)
    if len(years) != 1 or (named and named != {ticker}) or catalog.explicit_exclusions(question, as_of):
        return None
    current, = years
    if not {current - 1, current} <= set(resolved.fact_years):
        return None
    text = FOLLOWUP_LEAD.sub("", without_years(without_issuers(question, catalog, as_of))).strip()
    metric, alias = basis
    # Only the same inherited scope disambiguates the colloquial short form.
    if metric == "operating_cash_flow":
        alias = rf"(?:{alias}|经营(?:活动)?现金)"
    match = re.fullmatch(rf"(?:的\s*)?(?:{SCOPE}\s*)?(?:{alias}|这项指标|该指标)\s*(?P<delta>.+)", text, re.IGNORECASE)
    if not match or not CURRENT_DELTA.fullmatch(match["delta"].strip()):
        return None
    return ScopedFinancialFollowup(ToolCall(
        operation="difference", metric=metric,
        targets=[Target(ticker=ticker, year=year) for year in (current, current - 1)],
    ), prior.id, "verified_annual_delta")


def cash_basis_restore(prepared, turn, prior, catalog, as_of):
    question = prepared.request.question
    clauses = [part.strip() for part in CLAUSE.split(question) if part.strip()]
    target = explicit_fiscal_years(question)
    if (
        len(clauses) != 2 or len(target) != 1
        or not RESTORE_CASH_BASIS.fullmatch(clauses[0])
        or not USD_BILLIONS_REPLY.fullmatch(without_years(clauses[1]))
        or not prior.result.resolved_intent
    ):
        return None
    year, = target
    tickers = set(prior.result.resolved_intent.tickers)
    if len(tickers) != 1:
        return None
    ticker, = tickers
    candidates = []
    for row in prepared.recent_turns:
        answer = row.result
        scope = answer.resolved_intent if answer else None
        source = row.input.raw_message
        if (
            row.conversation_id == turn.conversation_id and row.sequence < turn.sequence and row.status == "completed"
            and answer and answer.prompt_id == "decimal-v1" and answer.outcome in {Outcome.ANSWERED, Outcome.PARTIAL}
            and scope and scope.tickers == [ticker] and scope.business_scope == "consolidated"
            and scope.metric == scope.formula == "fcf" and year in scope.fact_years
            and CASH_PPE_PROXY.search(source) and not REPORTED_FCF.search(source)
            and names_in(source, catalog, as_of) == {ticker}
            and report_supports_prior_scope(answer, ticker, set(scope.fact_years), catalog)
        ):
            candidates.append(row)
    if not candidates:
        return None
    anchor = min(candidates, key=lambda row: row.sequence)
    if any(
        row.conversation_id != turn.conversation_id or row.input.interaction == "topic_switch"
        or (names_in(row.input.raw_message, catalog, as_of) - {ticker})
        for row in prepared.recent_turns if anchor.sequence < row.sequence < turn.sequence
    ):
        return None
    return ScopedFinancialFollowup(
        ToolCall(operation="fcf", targets=[Target(ticker=ticker, year=year)]),
        anchor.id, "verified_cash_basis_restore", usd_billions=True,
    )


def saved_column_delta(prepared, turn, catalog, read_older):
    """Compile the unambiguous report-period minus saved-column operation.

    The saved definition authorizes an edition, not a cached number. Match only
    the requested expression; other operations and ambiguous variants stay out.
    """
    ctx = prepared.planning_context
    if (not ctx or ctx.comparison_status != "available" or not ctx.comparison
            or ctx.pending_clarification or turn.input.interaction != "message"
            or turn.input.comparison_patch or turn.input.scope_patch.clear
            or prepared.request.reading_context or (prepared.cutoff and prepared.cutoff.needs_clarification)):
        return None
    basis = ctx.comparison.basis
    metric = basis.metric
    if (metric not in ALIASES or metric in Formula or basis.presentation != "reported"
            or basis.business_members or not re.fullmatch(SCOPE, basis.business_scope, re.IGNORECASE)
            or not basis.source_document_id):
        return None
    text = prepared.request.question.strip()
    if quoted_metrics(text) != {metric}:
        return None
    # A closed expression prevents reversing the operands or dropping another task.
    term = rf"(?:{SCOPE}\s*)?{ALIASES[metric]}"
    expression = re.match(
        rf"(?:(?:切回|回到|沿用|用|按)(?:最初|原先|原来|之前|当时)?(?:的|那份)?(?:年报|报告|底稿)[，,。 ]*)?"
        rf"(?:请|用|算一下|计算|把)*\s*(?:报告年(?:度)?|年报当年|报告期)(?:的)?\s*{term}\s*(?:减去?|[-−])\s*"
        rf"(?:我|我们)?(?:之前|原先|已)?(?:设定|确认|定|保存)?(?:的)?(?:基准|基线|参照)"
        rf"|(?:the )?(?:report|filing)[ -]year\s+{term}\s+(?:minus|[-−])\s+(?:the |our )?(?:saved |original )?baseline",
        text, re.IGNORECASE,
    )
    if not expression:
        return None
    tail = text[expression.end():].strip(" ，,。！？?!")
    if tail and not re.fullmatch(
        r"(?:(?:只|仅)(?:报|给|列|要|显示)(?:差额|结果)[，, ]*)?(?:单位(?:为)?|用|以)?(?:百万美元|十亿美元)?"
        r"|(?:in )?USD (?:millions|billions)", tail, re.IGNORECASE,
    ):
        return None
    doc = catalog.by_id.get(basis.source_document_id)
    cutoff = prepared.cutoff.effective if prepared.cutoff else prepared.request.as_of
    scope = prepared.request.confirmed_context or {}
    if (not doc or doc.ticker != basis.ticker or doc.filed_at > cutoff.isoformat()
            or doc.fiscal_year <= basis.base_fiscal_year
            or any(value for field, value in scope.items() if field not in {"as_of", "exclude_later_filings"})
            or not scope.get("exclude_later_filings", True)):
        return None
    origin_id = ctx.comparison.confirmed_in_turn_id
    rows = prepared.recent_turns
    if not any(t.id == origin_id for t in rows) and read_older:
        rows = read_older(turn.sequence, 24)
    prior = next((r for r in rows if r.id == origin_id and r.conversation_id == turn.conversation_id
                  and r.can_update_context and r.sequence < turn.sequence), None)
    if (not prior or not prior.result or prior.result.outcome != Outcome.ANSWERED
            or not verified_history_sources(prior.result, catalog, cutoff)
            or prior.result.comparison_definition != basis
            or prior.result.report_document_ids != [doc.id]):
        return None
    billions = bool(re.search(r"十亿|billions", tail, re.IGNORECASE))
    if not re.search(r"百万|十亿|millions|billions", tail, re.IGNORECASE):
        if not re.fullmatch(r"(?:百万美元|十亿美元|USD (?:millions?|billions?))", basis.unit or "", re.IGNORECASE):
            return None
        billions = bool(re.search(r"十亿|billion", basis.unit, re.IGNORECASE))
    return ScopedFinancialFollowup(
        ToolCall(operation="difference", metric=metric, targets=[
            Target(ticker=doc.ticker, year=y) for y in (doc.fiscal_year, basis.base_fiscal_year)
        ]), origin_id, "verified_saved_column_delta", usd_billions=billions,
    )


def bind_followup(prepared, turn, catalog):
    scope = prepared.request.confirmed_context or {}
    if (
        turn.input.interaction != "message" or turn.input.comparison_patch
        or turn.input.scope_patch.clear
        or set(turn.input.scope_patch.set.model_fields_set) - {"as_of"}
        or any(scope.get(key) for key in (
            "ticker", "report_document_id", "report_years", "companies", "excluded_tickers", "date_precision",
        ))
        or not scope.get("exclude_later_filings", True)
        or (prepared.cutoff and prepared.cutoff.needs_clarification)
    ):
        return None
    prior = next((
        item for item in prepared.recent_turns if item.conversation_id == turn.conversation_id
        and item.sequence == turn.sequence - 1 and item.status == "completed"
        and item.result and not item.result.error_code
    ), None)
    if not prior:
        return None
    as_of = prepared.cutoff.effective if prepared.cutoff else prepared.request.as_of
    if turn.input.clarification_id:
        return confirmed_comparison(prepared, turn, prior, catalog, as_of)
    if (
        not prepared.planning_context or prepared.planning_context.pending_clarification
        or prepared.planning_context.comparison_status != "inactive"
    ):
        return None
    return annual_delta(prepared, prior, catalog, as_of) or cash_basis_restore(prepared, turn, prior, catalog, as_of)
