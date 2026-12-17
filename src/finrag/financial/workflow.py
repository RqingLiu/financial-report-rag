"""Opt-in financial tools and a bounded conversation supervisor."""

import re
from dataclasses import dataclass, replace
from datetime import date
from functools import lru_cache
from typing import TYPE_CHECKING, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from psycopg import Error
from psycopg.errors import ConnectionTimeout, QueryCanceled
from pydantic import ValidationError

from finrag.agent.conversation import EvidenceReceipt
from finrag.agent.conversation_cutoff import confirms_existing_date, resolve_cutoff
from finrag.agent.conversation_layers import bound_recent_context, later_correction
from finrag.agent.conversation_planning import (
    ConversationPlan,
    PeerReference,
    PriorUserTurn,
    clarification_plan,
    early_conversation_decision,
    plan_conversation_request,
    preserves_retry_scope,
    prune_history_delivery,
    validate_conversation_plan,
)
from finrag.agent.planner import Catalog, Contract, PlanCacheMiss, PlanRejected, Request
from finrag.agent.policy import PolicyStop, RunControl, bind_control
from finrag.agent.scope import (
    FACT_YEAR,
    alias_spans,
    explicit_fiscal_years,
    literal_versions,
    normalized_forms,
)
from finrag.agent.scope_gate import standalone_scope_reply
from finrag.agent.state import (
    ComparisonBasis,
    ComparisonSources,
    ConversationTurn,
    Outcome,
    PeerOrder,
    RankedIssuer,
    ResolvedIntent,
    TurnResult,
)
from finrag.answering.inventory_days import (
    InventoryDaysCall,
    bind_inventory_days,
    inventory_days_requested,
)
from finrag.core.config import ROOT
from finrag.core.tracing import Trace
from finrag.financial.data_agent import select_tool
from finrag.financial.delivery import (
    SAME_FILING,
    FilingPin,
    FinancialDelivery,
    check_displayed_results,
    filing_scope,
    matches_filing,
    quoted_metrics,
    receipt_display,
    requested_reduction,
    scoped_receipt,
    verified_history_sources,
)
from finrag.financial.explanation import (
    CITATION,
    ExplanationHandoff,
    bind_explanation_amounts,
    delivered_amounts,
    period_explanation,
    prepare_explanation,
    prepare_independent_disclosure,
    ranked_explanation,
    review_explanation,
)
from finrag.financial.followup import bind_followup, saved_column_delta
from finrag.financial.inventory_turnover import run_inventory_days, unavailable
from finrag.financial.publication_lookup import bind_publication_lookup, unavailable_annual_lookup
from finrag.financial.research_scope import bind_research_scope
from finrag.financial.store import read_facts
from finrag.financial.supervisor_skill import (
    AssignmentRepair,
    Delegation,
    SupervisorSkill,
    WorkerTask,
    anchored_growth,
    company_projection,
    consolidated_scope,
    inherited_growth_proposal,
    project_annual_operation,
    project_numeric_needs,
    review_coverage,
    review_scope,
    validate_delegation,
)
from finrag.financial.synthesis import Delivery, Feedback, prepare_delivery
from finrag.financial.tools import (
    ALIASES,
    Formula,
    Receipt,
    Target,
    ToolCall,
    comparison_read,
    compile_calculation,
    display_unit,
    execute_tool,
    render_cash_flow_bridge,
    render_receipt,
    valid_receipt,
)
from finrag.providers.llm import BudgetExceeded, ProviderFailure
from finrag.providers.traced import TracedModel

if TYPE_CHECKING:
    from finrag.agent.conversation import PreparedTurn

SCOPE = r"(?:公司)?(?:合并(?:口径)?|consolidated)"
ASK = r"(?:是多少|多少|呢|分别是多少|各是多少|分别多少)?"
MIXED = re.compile(r"[，,；;。]|\band\b|并且|以及", re.IGNORECASE)
NATURAL_MIXED = re.compile(r"[？?]|并(?=解释|说明)|" + MIXED.pattern, re.IGNORECASE)
EXPLANATION = re.compile(
    r"^(?:并|再)?(?:解释|说明|管理层|为什么|原因)|^(?:what|how|why|explain|discuss)\b",
    re.IGNORECASE,
)
NATURAL_EXPLANATION = re.compile(
    r"^(?:(?:并|再|另外|另|也)\s*)?(?:请\s*)?(?:解释|说明|概述|总结|梳理|管理层|为什么|原因)"
    r"|^(?:(?:also|please)\s+)?(?:what|how|why|explain|discuss|summarize|outline|describe)\b",
    re.IGNORECASE,
)
EXPLANATION_LEAD = re.compile(r"^(?:也请|还想(?:知道|听听))\s*")
OLD_BASIS = re.compile(r"(?:按|沿用|用)\s*(?:之前|前面|先前|刚才|上次)\s*的?(?:口径|指标)")
CHANGE = r"(?:变化(?:了)?多少|(?:多|少|增|减|涨|降)(?:了)?多少|(?:是)?(?:变多|变少|增加|减少|增长|下降)(?:了)?吗|是升还是降)"
BARE_CHANGE_EXPLANATION = re.compile(
    r"(?:解释|说明|分析)\s*(?:一下\s*)?(?:这项|这个|其)?(?:同比)?(?:变化|变动|增减)(?:的原因)?[。？！.!?]*$"
    r"|\b(?:explain|account for|the reasons? for)\s+(?:this |the |its )?(?:year-over-year )?"
    r"(?:change|increase|decline)[.!?]*$",
    re.IGNORECASE,
)
OPTIONAL_FORMAT = re.compile(r"(?:先|再)?(?:单独)?(?:放|列|写)一行|[。；;]\s*(?:只给|只看|只要)\s*(?=[。？?\s]*$)")
USD_BILLIONS = re.compile(
    r"(?:如果|请|能不能|能否|可以)?\s*(?:换算?|折算|改用|用)(?:成|为)?\s*十亿美元(?:呢|吗)?[？?。]?"
    r"|(?:please\s+)?(?:convert(?:\s+(?:that|it))?\s+to|in)\s+(?:usd\s+billions|billions of dollars)[?.]?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Dispatch:
    task: ToolCall
    research: str | None
    reason: str
    history: tuple[str, ...] = ()
    report_ids: tuple[str, ...] = ()
    usd_billions: bool = False
    deliveries: tuple[FinancialDelivery, ...] = ()
    strict_filing: bool = False
    unavailable_year: int | None = None

    @property
    def ordered_operands(self):
        return any(d.ordered_operands for d in self.deliveries)

    @property
    def reduction(self):
        return requested_reduction(self.deliveries) or self.task.reduction


def prior_metric(prepared, tickers, read_older, turn):
    visible = prepared.recent_turns
    older = read_older(min((row.sequence for row in visible), default=turn.sequence), 24) if read_older else []
    candidates = {}
    for row in (*visible, *older):
        result = row.result
        intent = result.resolved_intent if result else None
        if (
            row.conversation_id == turn.conversation_id
            and row.sequence < turn.sequence and row.status == "completed"
            and result and result.outcome == Outcome.ANSWERED and result.prompt_id == "decimal-v1"
            and intent and set(intent.tickers) == tickers
            and intent.metric in ALIASES and intent.business_scope == "consolidated"
        ):
            previous = candidates.get(intent.metric)
            if previous is None or row.sequence > previous.sequence:
                candidates[intent.metric] = row
    if len(candidates) != 1:
        return None, None
    metric, source = next(iter(candidates.items()))
    ticker, = tickers
    if any(later_correction(row, after=source.sequence, turn=turn, ticker=ticker)
           for row in (*visible, *older)):
        return None, None
    return metric, source.id


def confirmed_issuer(prepared, scope):
    """Inherit one issuer from explicit confirmation or a verified recent focus."""
    selected = {row["ticker"] for row in scope.get("companies") or []}
    if scope.get("ticker"):
        selected.add(scope["ticker"])
    if selected:
        return (selected, None) if len(selected) == 1 else (set(), None)
    context = prepared.planning_context
    if context and context.latest_focus and context.latest_focus_turn_id:
        tickers = set(context.latest_focus.tickers)
        if len(tickers) == 1:
            return tickers, context.latest_focus_turn_id
    return set(), None


def unit_followup(prepared, turn):
    """Project one prior verified lookup into a display-only scale change."""
    if (
        not USD_BILLIONS.fullmatch(prepared.request.question.strip()) or turn.input.clarification_id
        or turn.input.interaction == "topic_switch" or (prepared.cutoff and prepared.cutoff.needs_clarification)
    ):
        return None
    patch = turn.input.scope_patch
    if patch.clear or patch.set.model_fields_set or turn.input.comparison_patch:
        return None
    prior = next((row for row in prepared.recent_turns
                  if row.sequence == turn.sequence - 1 and row.conversation_id == turn.conversation_id), None)
    result = prior.result if prior and prior.status == "completed" else None
    cutoff = prepared.cutoff.effective if prepared.cutoff else prepared.request.as_of
    intent = result.resolved_intent if result else None
    if (
        not result or result.outcome != Outcome.ANSWERED or result.prompt_id != "decimal-v1"
        or result.disclosure_as_of != cutoff or not result.report_document_ids
        or not intent or intent.business_scope != "consolidated" or intent.formula
        or intent.metric not in ALIASES.keys() - Formula.keys()
        or len(intent.tickers) != 1 or len(intent.fact_years) != 1
    ):
        return None
    call = ToolCall(operation="lookup", metric=intent.metric,
                    targets=[Target(ticker=intent.tickers[0], year=intent.fact_years[0])])
    return Dispatch(call, None, "verified_prior_lookup_unit_conversion", (prior.id,),
                    tuple(result.report_document_ids), usd_billions=True)


def choose_dispatch(prepared, turn, catalog, read_older=None, *, natural=False):
    request, context = prepared.request, prepared.planning_context
    cutoff = prepared.cutoff
    if (
        (context and (context.pending_clarification or context.comparison_status != "inactive"))
        or turn.input.interaction == "topic_switch"
        or turn.input.comparison_patch or (cutoff and cutoff.needs_clarification)
    ):
        return None
    scope = request.confirmed_context or {}
    numeric_text, research = request.question.strip(), None
    for separator in (NATURAL_MIXED if natural else MIXED).finditer(request.question):
        remainder = request.question[separator.end():].strip()
        objective = EXPLANATION_LEAD.sub("", remainder) if natural else remainder
        if EXPLANATION.match(objective) or (natural and NATURAL_EXPLANATION.match(objective)):
            numeric_text, research = request.question[:separator.start()].strip(), remainder
            break
    as_of = cutoff.effective if cutoff else request.as_of
    issuers = catalog.issuer_text(numeric_text, as_of)
    tickers = catalog.mentions(issuers)
    years = explicit_fiscal_years(numeric_text)
    issuer_source = None
    if natural and not tickers and not catalog.business_mentions(numeric_text, as_of):
        tickers, issuer_source = confirmed_issuer(prepared, scope)
    confirmed = {row["ticker"] for row in scope.get("companies") or []}
    if scope.get("ticker"):
        confirmed.add(scope["ticker"])
    if (
        not tickers or not years or len(tickers) * len(years) > 6 or (len(tickers) > 1 and len(years) > 1)
        or (confirmed and not tickers <= confirmed)
        or tickers & set(scope.get("excluded_tickers", []))
        or catalog.explicit_exclusions(request.question, as_of)
        or (research and catalog.mentions(catalog.issuer_text(research, as_of)) - tickers)
    ):
        return None
    # Handle only tight task grammar. Unknown qualifiers use the legacy planner.
    text = list(numeric_text)
    for match in alias_spans(issuers, catalog.companies):
        start, end = match[:2]
        text[start:end] = " " * (end - start)
    text = FACT_YEAR.sub(" ", "".join(text)).strip(" ?？。，,")
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"^(?:换一个问题|切到|换看|回到|查一下|比较|对比|compare)\s*|\b(?:and|vs\.?|versus)\b|[和与、，,]", " ", text,
                  flags=re.IGNORECASE).strip()
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"^(?:查一下|看一下)\s*", "", text)
    if natural:
        text = OPTIONAL_FORMAT.sub("", text).strip(" .。")
        text = re.sub(r"^(?:请\s*)?(?:帮我|给我|先|再|从|把)\s*|\s*(?<=\s)到\s*", "", text).strip()
        text = re.sub(r"^(?:到|至)\s*|\s+(?:到|至)(?=\s|的)", "", text).strip()
        text = text.removeprefix("的").strip()
        text = re.sub(
            r"^(?:what (?:is|was|were)|how much (?:is|was)|show me)\s+", "", text, flags=re.IGNORECASE,
        )
        text = re.sub(r"^(?:['’]s|the)\s+|\s+(?:in|for)$", "", text, flags=re.IGNORECASE).strip()
    anchor = None
    natural_change = False
    if OLD_BASIS.fullmatch(text) and len(tickers) == 1:
        metric, anchor = prior_metric(prepared, tickers, read_older, turn)
        if metric is None:
            return None
        selected_operation = metric if metric in {"gross_margin", "fcf"} else "lookup"
    else:
        for metric, alias in ALIASES.items():
            prefix = rf"(?:{SCOPE}\s*)?" if natural and metric != "fcf" else SCOPE
            change = rf"|{CHANGE}" if natural else ""
            if natural and metric == "revenue":
                alias = rf"(?:总营收|营业收入|{alias})"
            match = re.fullmatch(
                rf"{prefix}\s*(?:的\s*)?{alias}\s*(同比|yoy|差额|difference{change})?\s*{ASK}",
                text, re.IGNORECASE,
            )
            if match:
                operation = (match[1] or "").casefold()
                if natural and re.fullmatch(CHANGE, operation):
                    natural_change = True
                    operation = "difference"
                selected_operation = {"同比": "yoy", "差额": "difference"}.get(
                    operation, operation or (metric if metric in {"gross_margin", "fcf"} else "lookup"),
                )
                break
        else:
            return None
    if selected_operation in {"yoy", "difference"} and len(tickers) != 1:
        return None
    if selected_operation == "yoy" and len(years) == 1:
        years.add(next(iter(years)) - 1)
    if selected_operation in {"yoy", "difference"} and len(years) != 2:
        return None
    if selected_operation in {"yoy", "difference"} and metric in Formula:
        return None
    if selected_operation == "difference":
        ordered_years = [int(m[1] or m[2]) for m in FACT_YEAR.finditer(numeric_text)]
        years = [year + 2000 if year < 100 else year for year in ordered_years]
        if len(years) != 2 or len(set(years)) != 2:
            return None
        # Natural trend requests express later minus earlier regardless of mention order.
        if natural_change:
            years = sorted(years, reverse=True)
    else:
        years = sorted(years, reverse=True)
    report_ids = []
    ids = scope.get("report_document_id")
    if ids:
        report_ids = [ids]
    elif scope.get("report_years") or any(c.get("report_years") for c in scope.get("companies") or []):
        restrictions = {c["ticker"]: c["report_years"] for c in scope.get("companies") or []}
        report_ids = [
            f.id for f in catalog.filings if f.ticker in tickers
            and f.fiscal_year in restrictions.get(f.ticker, scope.get("report_years") or [])
        ]
        if not report_ids:
            return None
    task = ToolCall(operation=selected_operation, metric=None if selected_operation in {"gross_margin", "fcf"} else metric,
                    targets=[Target(ticker=ticker, year=year) for ticker in sorted(tickers) for year in years])
    source = anchor or issuer_source
    reason = ("verified_prior_intent" if anchor else "inherited_single_issuer" if issuer_source
              else "natural_annual_metric" if natural else "explicit_consolidated_metric")
    return Dispatch(task, research, reason, (source,) if source else (), tuple(report_ids))


class SupervisorPlan(Contract):
    source: Literal[
        "explicit", "resolved_annual_scope", "verified_followup", "supervisor_model",
        "research_cache", "research_recovery", "research",
    ]
    as_of: date
    financial: ToolCall | None = None
    inventory: InventoryDaysCall | None = None
    explanation: str | None = None
    reason: str
    history_source_turn_ids: tuple[str, ...] = ()
    report_document_ids: tuple[str, ...] = ()
    usd_billions: bool = False
    deliveries: tuple[FinancialDelivery, ...] = ()
    strict_filing: bool = False
    unavailable_year: int | None = None

    @classmethod
    def from_dispatch(cls, dispatch, source, cutoff):
        if dispatch is None:
            return cls(source="research", as_of=cutoff, reason="use_existing_scope_and_research_planner")
        return cls(
            source=source, as_of=cutoff, financial=dispatch.task, explanation=dispatch.research, reason=dispatch.reason,
            history_source_turn_ids=dispatch.history, report_document_ids=dispatch.report_ids,
            usd_billions=dispatch.usd_billions, deliveries=dispatch.deliveries, strict_filing=dispatch.strict_filing,
            unavailable_year=dispatch.unavailable_year,
        )

    def assignment(self):
        if self.financial is None:
            return None
        return Dispatch(
            self.financial, self.explanation, self.reason, self.history_source_turn_ids, self.report_document_ids,
            self.usd_billions, self.deliveries, self.strict_filing, self.unavailable_year,
        )


class State(TypedDict, total=False):
    plan: SupervisorPlan
    comparison_sources: ComparisonSources
    supervisor_resolution: ConversationPlan
    delegation: Delegation
    route: Literal["data", "research", "data_then_research"]
    schedule: Literal["single", "serial", "parallel"]
    independent: ExplanationHandoff | None
    data_operation: str
    dispatch_parent: str | None
    data_stages: list[dict]
    receipt: Receipt
    verified_receipt: Receipt
    selected_dispatch: Dispatch
    inventory_result: TurnResult
    research: TurnResult
    evidence_receipt: EvidenceReceipt | None
    research_nodes: int
    research_proof: "ResearchProof"
    explanation: ExplanationHandoff | None
    research_fallback: bool
    peer_request: Request | None
    peer_status: str | None
    delivery_history: tuple[str, ...]
    delivery: Delivery
    feedback: Feedback | None
    result: TurnResult


@dataclass
class Work:
    executor: "FinancialTurnExecutor"
    prepared: "PreparedTurn"
    turn: ConversationTurn
    trace: "Trace"
    control: "RunControl"
    catalog: Catalog | None = None


@dataclass(frozen=True)
class ResearchProof:
    draft: dict
    evidence: list[dict]


def use_supervisor_model(work, dispatch, inventory):
    prepared, executor = work.prepared, work.executor
    context = prepared.planning_context
    question = prepared.request.question
    return bool(
        getattr(executor.legacy, "model", None) is not None
        and context and not inventory and not dispatch
        and not prepared.plan and not prepared.presentation_prior
        and not prepared.period_lookup and not prepared.customer_disclosure and not prepared.cash_flow_basis
        and not prepared.table_request and not prepared.comparison_reuse and not work.turn.input.comparison_patch
        and not (prepared.cutoff and prepared.cutoff.needs_clarification)
        and not context.pending_clarification and context.comparison_status == "inactive"
        and not standalone_scope_reply(question)
    )


def cached_research_plan(work, request, context):
    config = work.executor.legacy.config
    try:
        plan, event = plan_conversation_request(
            request, context, work.catalog, config.pipeline, None, ROOT / "data/cache/plans",
            focus=config.conversation_focus, group_scope=config.group_scope_planning, cache_only=True,
        )
    except (PlanCacheMiss, KeyError, ValueError):
        return None
    # These handoffs require the evidence or session work owned by the existing executor.
    if event.get("comparison_definition") or event.get("source") == "segment_margin_followup":
        return None
    # An old Research plan cannot express which edition the user chose.
    if any(sum(f.filed_at <= str(request.as_of) for f in work.catalog.by_company_year.get((c.ticker, y), ())) > 1
           for c in plan.research.companies for y in c.report_years):
        return None
    return plan if event.get("cached") else None


def research_only_scope(request, plan):
    if plan.research.action != "retrieve":
        return False
    text = " ".join((request.question, plan.intent.question, plan.intent.metric or "",
                     *(need.description for need in plan.research.needs)))
    return not any(re.search(alias, text, re.IGNORECASE) for alias in ALIASES.values()) and not (
        {part for part in re.split(r"[^a-z_]+", text.casefold()) if part} & (ALIASES.keys() | {"inventory_days"})
    ) and not inventory_days_requested(text)


def continue_with_history(work, request, context, model, lookup, initial, ask):
    """At most one verified memory read and one continuation of the same plan."""
    recovery = getattr(work.executor.legacy, "history_recovery", None)
    audit = {"requested": lookup.model_dump(mode="json"), "continued": False}

    def stop(reason):
        audit["reason"] = reason
        questions = initial.research.clarification_questions if initial.research.action == "clarify" else []
        return clarification_plan(request, questions or ["请确认要沿用的历史口径。"], reason), {}

    if (initial.research.action != "clarify" or initial.data or initial.retained_result_ids
            or context.required_history_turn_id or recovery is None):
        result, event = stop("invalid_or_unavailable_history_request")
    else:
        try:
            context, decision = recovery.recover(request, context, work.catalog, model, work.trace, lookup)
        except Error as exc:
            # Never retry a historical request as an unscoped current-turn question.
            audit["dependency_error"] = type(exc).__name__
            result, _ = stop("history_read_unavailable")
            return result, {"history_resolution": audit}, context
        audit.update(decision.model_dump(mode="json", exclude={"excerpt"}))
        if not decision.anchor_id:
            result, event = stop(decision.reason)
        else:
            work.prepared = replace(work.prepared, planning_context=context, history_decision=decision)
            audit["continued"] = True
            try:
                result, event = ask(context)
            except PlanRejected:
                result, event = stop("unverified_history_continuation")
            if getattr(getattr(result, "execution", None), "history", None):
                result, event = stop("repeated_history_request")
    return result, {**event, "history_resolution": audit}, context


def cutoff_matches(quote, request, cutoff, context, intent):
    """A repeated historical date may confirm, but never set, a disclosure boundary."""
    if not quote:
        return True
    if not cutoff or cutoff.needs_clarification or cutoff.effective != request.as_of:
        return False
    if cutoff.reason != "conversation_default":
        return quote in request.question
    if confirms_existing_date(request.question, quote, request.as_of):
        return True
    # A same-day reference is valid only when the immediately preceding
    # committed scope explicitly established this exact date.
    if (quote in request.question and re.match(r"^(?:当日|当天|on (?:that|the same) day\b)", quote, re.IGNORECASE)
            and context.recent_users and (anchor := context.recent_users[-1]).verified_filings
            and anchor.turn_id in intent.history_source_turn_ids):
        previous = resolve_cutoff(anchor.question, request.as_of)
        if previous.reason == "explicit_date" and previous.effective == request.as_of:
            return True
        if any(confirms_existing_date(anchor.question, clause.strip(), request.as_of)
               for clause in re.split(r"[，,；;。！？?\n]", anchor.question)):
            return True
    quoted = resolve_cutoff(quote, request.as_of)
    if quoted.reason != "explicit_date" or quoted.effective != request.as_of:
        return False
    for turn in context.recent_users:
        if turn.turn_id in intent.history_source_turn_ids and quote in turn.question:
            prior = resolve_cutoff(turn.question, request.as_of)
            if prior.reason == "explicit_date" and prior.effective == request.as_of:
                return True
    return False


def verified_order(receipt):
    """Call only after a verified issuer comparison has been committed for delivery."""
    if receipt.missing or receipt.error_code:
        return None
    facts = [f for row in receipt.values for f in row.operands]
    if len(facts) != 2:
        return None
    high, low = sorted(facts, key=lambda f: f.value, reverse=True)
    if (high.value == low.value or high.metric != low.metric or high.currency != low.currency
            or high.ticker == low.ticker or any(not re.fullmatch("[a-f0-9]{64}", f.document_hash) for f in facts)):
        return None

    def pin(f):
        return RankedIssuer(ticker=f.ticker, year=f.fact_fy, document_id=f.document_id, document_hash=f.document_hash)

    return PeerOrder(metric=high.metric, higher=pin(high), lower=pin(low))


def with_verified_order(work, request, context):
    """Reuse an order only for the same committed focus and unchanged source snapshot."""
    if not context or not context.latest_focus or not context.recent_users or context.pending_clarification:
        return context
    anchor = context.recent_users[-1]
    if (anchor.turn_id != context.latest_focus_turn_id or context.comparison_status != "inactive"
            or work.turn.input.interaction == "topic_switch"):
        return context
    prior = next((t for t in work.prepared.recent_turns if t.id == anchor.turn_id
                  and t.conversation_id == work.turn.conversation_id and t.sequence == work.turn.sequence - 1
                  and t.status == "completed" and t.input.raw_message == anchor.question), None)
    result = prior.result if prior else None
    if (not result or result.error_code or result.outcome != Outcome.ANSWERED
            or result.disclosure_as_of != request.as_of
            or result.resolved_intent != context.latest_focus):
        return context
    # The year of a comparative column is not necessarily the year of its filing.
    # Attach only identifiers recoverable from the current authorized catalog.
    docs = [work.catalog.by_id.get(key) for key in result.report_document_ids]
    if not 0 < len(docs) <= 8 or any(
        not d or d.filed_at > request.as_of.isoformat() or d.ticker not in context.latest_focus.tickers
        for d in docs
    ):
        return context
    if not verified_history_sources(result, work.catalog, request.as_of):
        return context
    filings = sorted({(d.ticker, d.fiscal_year) for d in docs})
    if result.route != "financial_tools" or not result.peer_order:
        updated = anchor.model_copy(update={"verified_filings": filings})
        return context.model_copy(update={"recent_users": [*context.recent_users[:-1], updated]})
    order = result.peer_order
    ref = PeerReference(metric=order.metric, explained_issuer=order.explained_issuer,
                        higher=(order.higher.ticker, order.higher.year),
                        lower=(order.lower.ticker, order.lower.year))
    updated = anchor.model_copy(update={"verified_order": ref, "verified_filings": filings})
    return context.model_copy(update={"recent_users": [*context.recent_users[:-1], updated]})


def opening_context(work, request, context, *, origins=None):
    """Expose at most one original user message, only for explicit opening references."""
    from finrag.agent.conversation_history import OPENING_REFERENCE

    turn, read = work.turn, work.executor.read_older
    if (not read or not 3 < turn.sequence <= 25 or turn.input.interaction == "topic_switch"
            or context.pending_clarification or context.comparison_status != "inactive"
            or context.archived_user or context.required_history_turn_id
            or not any(word in request.question.casefold() for word in OPENING_REFERENCE)):
        return context
    rows = sorted(read(turn.sequence, turn.sequence - 1), key=lambda r: r.sequence)
    if ([r.sequence for r in rows] != list(range(1, turn.sequence))
            or any(r.conversation_id != turn.conversation_id or r.input.interaction == "topic_switch" for r in rows)):
        return context
    first = rows[0]
    result = first.result
    if (not first.can_update_context or not result or result.outcome != Outcome.ANSWERED
            or result.disclosure_as_of != request.as_of or len(first.input.raw_message) > 512):
        return context
    archived = PriorUserTurn(turn_id=first.id, question=first.input.raw_message)
    projected = context.model_copy(update={"archived_user": archived})
    try:
        bounded, _ = bound_recent_context(projected)
    except ValueError:
        return context
    if bounded.recent_users != context.recent_users:
        return context
    if origins is not None:
        origins.append(first)
    return projected


def clarification_anchor(resolved, request, context, catalog):
    """Suggest one verified source for review. Never turn a clarification into an answer."""
    if (resolved.research.action != "clarify" or resolved.intent.tickers or not context.latest_focus
            or context.comparison_status != "inactive" or context.pending_clarification
            or context.required_history_turn_id or not context.recent_users or request.reading_context
            or any((request.confirmed_context or {}).get(k)
                   for k in ("ticker", "companies", "excluded_tickers", "report_years", "report_document_id"))
            or catalog.mentions(request.question)
            or catalog.business_mentions(request.question, request.as_of)
            or getattr(getattr(resolved, "execution", None), "history", None)
            or getattr(getattr(resolved, "execution", None), "refusal", None)):
        return None
    prior = context.recent_users[-1]
    if prior.turn_id != context.latest_focus_turn_id or not prior.verified_filings:
        return None
    explained = prior.verified_order and prior.verified_order.explained_issuer
    if not explained and not (len(context.latest_focus.tickers) == 1 and SAME_FILING.search(request.question)):
        return None
    filings = [pair for pair in prior.verified_filings if not explained or pair[0] == explained]
    if len(filings) != 1:
        return None
    ticker, year = filings[0]
    editions = catalog.by_company_year.get((ticker, year), ())
    if (ticker not in context.latest_focus.tickers
            or sum(f.filed_at <= str(request.as_of) for f in editions) != 1):
        return None
    years = explicit_fiscal_years(request.question) or set(context.latest_focus.fact_years)
    if (not years or max(years) > year or (resolved.intent.fact_years and set(resolved.intent.fact_years) != years)):
        return None
    return {"tickers": [ticker], "reports": filings, "fact_years": sorted(years), "source_turn_id": prior.turn_id}


def propose_tasks(work, request):
    prepared, legacy = work.prepared, work.executor.legacy
    context, _ = bound_recent_context(with_verified_order(work, request, prepared.planning_context))
    # Keep server receipts local. The model sees only the bounded projection.
    origins = [t for t in prepared.recent_turns if t.conversation_id == work.turn.conversation_id
               and t.sequence < work.turn.sequence]
    projected = opening_context(work, request, context, origins=origins)
    if projected is not context:
        context = projected
        work.prepared = prepared = replace(prepared, planning_context=context)
    early, metadata = early_conversation_decision(request, context, prepared.cutoff, work.catalog)
    if early is not None or metadata is not None:
        return {}, None, {"decision": "existing_scope_resolution", "model_called": False}
    if (not context.pending_clarification and context.comparison_status == "inactive"
            and not context.required_history_turn_id and (gap := unavailable_annual_lookup(request, work.catalog))):
        ticker, year, metric, last = gap
        boundary = TurnResult(
            outcome=Outcome.INSUFFICIENT, route="filing_metadata", reason="annual_period_unavailable",
            disclosure_as_of=request.as_of,
            answer=(f"截至 {request.as_of}，资料库中可用的 {ticker} 年报只覆盖到 FY{last}。"
                    f"没有可核实 FY{year} 这项金额的年度报表，不能用其他年度的数字代替。"),
        )
        return {"result": boundary}, None, {
            "decision": boundary.reason, "model_called": False, "ticker": ticker, "metric": metric,
            "requested_year": year, "last_eligible_year": last,
        }
    cached = cached_research_plan(work, request, context)
    if cached and research_only_scope(request, cached):
        return {"supervisor_resolution": cached}, None, {
            "decision": "validated_research_cache", "model_called": False, "cache_hit": True,
        }
    model = TracedModel(legacy.model, work.trace)

    def ask(current):
        return plan_conversation_request(
            request, current, work.catalog, legacy.config.pipeline, model, ROOT / "data/cache/plans",
            focus=legacy.config.conversation_focus, group_scope=legacy.config.group_scope_planning,
            skill=SupervisorSkill, prior_turns=origins,
        )

    repair_trigger = None
    try:
        resolved, event = ask(context)
    except PlanRejected as exc:
        rejection = {"rejection_code": str(exc).split(":", 1)[0], "model_called": True}
        if getattr(exc, "data_rejection", None):
            rejection["initial_data_rejection"] = exc.data_rejection
        locked = getattr(exc, "retry_scope", {})
        if locked:
            rejection["confirmed_scope"] = locked
        if cached and preserves_retry_scope(cached, locked):
            return {"supervisor_resolution": cached}, None, {
                "decision": "proposal_rejected_use_research_cache", "cache_hit": True, **rejection,
            }
        with work.trace.stage("financial_plan_recovery", {"trigger": rejection["rejection_code"]}) as span:
            work.control.repair("planner")
            retry_assignment = rejection["rejection_code"] in {"invalid_dependencies", "incomplete_retrieval_plan"}
            try:
                recovered, recovery = plan_conversation_request(
                    request, context, work.catalog, legacy.config.pipeline, model, ROOT / "data/cache/plans",
                    focus=legacy.config.conversation_focus, group_scope=legacy.config.group_scope_planning,
                    allow_repair=False, skill=AssignmentRepair if retry_assignment else None,
                    prior_turns=origins, retry_scope=locked,
                )
                if not preserves_retry_scope(recovered, locked):
                    raise PlanRejected("confirmed_scope_changed_during_repair")
                if getattr(getattr(recovered, "execution", None), "history", None):
                    raise PlanRejected("repair_requested_history")
            except PlanRejected as failure:
                code = str(failure).split(":", 1)[0]
                if getattr(failure, "data_rejection", None):
                    rejection["recovery_data_rejection"] = failure.data_rejection
                span["outputs"] = {"accepted": False, "rejection_code": code, **{
                    k: v for k, v in rejection.items() if k.endswith("data_rejection")
                }}
                return {"result": TurnResult(outcome=Outcome.INVALID, error_code="financial_plan_rejected")}, None, {
                    "decision": "proposal_rejected_without_verified_plan", "recovery_rejection_code": code, **rejection,
                }
            decision = {
                "decision": "accepted_research_recovery", "recovery_prompt_version": recovery.get("prompt_version"),
                "recovery_cache_hit": bool(recovery.get("cached")), **rejection,
            }
            span["outputs"] = {"accepted": True, "action": recovered.research.action, **decision}
            if not retry_assignment:
                return {"supervisor_resolution": recovered}, None, decision
            repair_trigger = rejection["rejection_code"]
            span["outputs"]["decision"] = "revalidated_assignment_plan"
            resolved, event = recovered, recovery
    review = None
    if (not repair_trigger and work.control.repairs["planner"] < work.control.policy.max_schema_repairs
            and work.control.model_calls < work.control.policy.max_model_calls
            and (anchor := clarification_anchor(resolved, request, context, work.catalog))):
        # Spend at most the existing repair allowance. The first clarification
        # stays valid if a second proposal conflicts or cannot resolve the intent.
        review = {"scope": anchor, "decision": "keep_clarification"}
        work.control.repair("planner")
        anchor["review_only"] = True
        try:
            candidate, reviewed = plan_conversation_request(
                request, context, work.catalog, legacy.config.pipeline, model, ROOT / "data/cache/plans",
                focus=legacy.config.conversation_focus, group_scope=False, allow_repair=False,
                skill=SupervisorSkill, prior_turns=origins, retry_scope=anchor,
            )
            if (candidate.research.action == "retrieve" and not getattr(candidate, "data", None)
                    and not getattr(getattr(candidate, "execution", None), "history", None)
                    and candidate.intent.history_source_turn_ids == [anchor["source_turn_id"]]):
                resolved, event = candidate, reviewed
                review["decision"] = "verified_research"
        except PlanRejected as exc:
            review["reason"] = str(exc).split(":", 1)[0]
        except PolicyStop as exc:
            if exc.outcome != Outcome.BUDGET:
                raise
            review["reason"] = exc.code
    if lookup := getattr(getattr(resolved, "execution", None), "history", None):
        resolved, event, context = continue_with_history(work, request, context, model, lookup, resolved, ask)
        if resolved.research.action != "retrieve" or event.get("comparison_definition"):
            return {"supervisor_resolution": resolved}, None, {
                "decision": "history_boundary", "history_resolution": event["history_resolution"],
                "model_called": True,
            }
    if event.get("comparison_definition") or event.get("source") == "segment_margin_followup":
        return {}, None, {"decision": "use_existing_state_commit_path", "model_called": not event.get("cached", False)}
    update: State = {"supervisor_resolution": resolved}
    execution = getattr(resolved, "execution", None)
    # The model may flag a restriction but cannot move the session cutoff.
    if execution and not cutoff_matches(execution.cutoff_quote, request, prepared.cutoff, context, resolved.intent):
        clarification = clarification_plan(request, ["请确认资料公开截止日期。"], "unresolved_publication_cutoff")
        return {"supervisor_resolution": clarification}, None, {
            "decision": "confirm_cutoff", "model_called": not event.get("cached", False),
        }
    proposed_tool = resolved.data.tool if getattr(resolved, "data", None) else None
    recovered = None
    if not execution and not event.get("data_rejection"):
        recovered = inherited_growth_proposal(resolved, request, context, work.catalog)
    if recovered:
        resolved = resolved.model_copy(update={"data": recovered})
    audit = {k: event[k] for k in ("history_resolution", "standby_data_needs", "syntax_repair", "target_expansion", "data_rejection", "unselected_peers", "data_field")
             if k in event}
    if review:
        audit["clarification_review"] = review
    if recovered:
        audit["tool_source"] = "previous_metric_same_filing"
    delegation = validate_delegation(
        resolved, request, context, work.catalog, prior_turns=origins, audit=audit,
    )
    if repair_trigger:
        audit.update(rejection_code=repair_trigger, revalidated_assignment=True)
    if (not repair_trigger and not delegation and audit.get("standby_data_needs")
            and audit.get("data_rejection") == "unsupported_business_scope"):
        # The standby builder has already checked the numerical projection. Keep
        # the complete Research fallback unless the original clauses are disjoint.
        work.control.repair("planner")
        with work.trace.stage("financial_scope_review", {"trigger": audit["data_rejection"],
                                                         "numeric_ids": list(resolved.data.need_ids)}) as span:
            decision = review_scope(resolved, request, model)
            audit["scope_review"] = decision
            span["outputs"] = {"owner_check": decision}
        if decision == "research":
            projected = company_projection(resolved)
            projected_audit = {}
            delegation = validate_delegation(
                projected, request, context, work.catalog, prior_turns=origins, audit=projected_audit,
            )
            if delegation:
                audit["original_rejection"] = audit.pop("data_rejection")
                audit.update(projected_audit)
                audit.update(tool_source="scope_review", business_scope_owner="research")
                resolved = projected
    if not execution and not delegation:
        annual = project_annual_operation(resolved, request, work.catalog, event)
        pinned = None
        projected = annual
        if not projected and not event.get("data_rejection"):
            pinned = anchored_growth(resolved, request, context, work.catalog, prepared.recent_turns)
            projected = pinned or project_numeric_needs(resolved, request, work.catalog)
        if projected and projected != resolved:
            projected_audit = {}
            delegation = validate_delegation(
                projected, request, context, work.catalog, prior_turns=origins, audit=projected_audit,
            )
            if delegation:
                audit["original_rejection"] = audit.pop("data_rejection", "no_assignment")
                audit.update(projected_audit)
                audit["tool_source"] = ("verified_annual_operation" if annual else
                                        "same_filing_anchor" if pinned else "numeric_need_projection")
                resolved = projected
            else:
                audit["projection_rejection"] = projected_audit.get("data_rejection", "unverified")
    if delegation and isinstance(delegation.task, InventoryDaysCall) and not legacy.config.verified_inventory_days:
        audit["data_rejection"] = "inventory_days_disabled"
        delegation = None
    if delegation:
        if delegation.research:
            try:
                validate_conversation_plan(
                    resolved.model_copy(update={"research": delegation.research.plan}),
                    request, context, work.catalog, legacy.config.pipeline,
                )
            except PlanRejected:
                audit["data_rejection"] = "invalid_residual_research_plan"
                delegation = None
        if delegation:
            update["delegation"] = delegation
            if audit.get("tool_source") in {"same_filing_anchor", "numeric_need_projection", "verified_annual_operation", "scope_review"}:
                update["supervisor_resolution"] = resolved
    if not delegation and getattr(resolved, "data", None):
        audit.setdefault("data_rejection", "unverified_assignment")
    return update, delegation, {
        **audit,
        "decision": ("accepted_verified_tool_fallback" if recovered else "accepted_data_assignment")
        if delegation else "accepted_research_plan",
        "model_called": (bool(repair_trigger) or review is not None or "scope_review" in audit
                         or (not event.get("cached", False) and event.get("model_called", True))),
        "cache_hit": event.get("cached", False),
        "prompt_version": event.get("prompt_version"),
        "repairs": event.get("repairs", 0) + int("scope_review" in audit or review is not None or bool(repair_trigger)),
        **({"linked_comparison_need": event["linked_comparison_need"]} if "linked_comparison_need" in event else {}),
        "proposed_need_ids": [need.id for need in resolved.research.needs],
        "history_source_turn_ids": resolved.intent.history_source_turn_ids,
        "data_need_ids": list(delegation.need_ids) if delegation else [],
        "proposed_operation": proposed_tool.operation if proposed_tool else None,
        "proposal": {"tool": proposed_tool.model_dump(mode="json") if proposed_tool else None,
                     "execution": execution.model_dump(mode="json") if execution else None,
                     "contract": "typed" if execution else "legacy"},
        "assignment_source": ("none" if not delegation else audit.get("tool_source")
                              or ("verified_fallback" if recovered else "assignment_repair" if repair_trigger else "planner")),
        "verified_operation": delegation.task.operation if delegation and isinstance(delegation.task, ToolCall) else None,
        "select_peer": delegation.select_peer if delegation else None,
    }


def plan_node(state: State, runtime: Runtime[Work]):
    work = runtime.context
    prepared = work.prepared
    question = prepared.request.question
    cutoff = prepared.cutoff.effective if prepared.cutoff else prepared.request.as_of
    work.control.enter_node("financial_plan")
    work.trace.operation_id = work.control.operation_id
    update: State = {}
    with work.trace.stage("financial_plan", {
        "question": question, "cutoff": str(cutoff), "confirmed_scope": prepared.request.confirmed_context,
        "focus_turn_id": prepared.planning_context.latest_focus_turn_id if prepared.planning_context else None,
    }) as span:
        dispatch = unit_followup(prepared, work.turn)
        inventory = None
        source = "resolved_annual_scope" if dispatch else "explicit"
        inventory_candidate = (
            getattr(work.executor.legacy.config, "verified_inventory_days", False)
            and not (prepared.cutoff and prepared.cutoff.needs_clarification)
            and not work.turn.input.comparison_patch
            and inventory_days_requested(question)
        )
        saved = prepared.planning_context and prepared.planning_context.comparison_status == "available"
        if dispatch is None and saved:
            work.control.before_sql()
            work.catalog = work.executor.legacy.store.catalog()
            if delta := saved_column_delta(prepared, work.turn, work.catalog, work.executor.read_older):
                doc = work.catalog.by_id[prepared.planning_context.comparison.basis.source_document_id]
                delivery = FinancialDelivery(
                    need_id="comparison", metric=delta.task.metric, targets=tuple(delta.task.targets),
                    operation="difference", unit="usd_billions" if delta.usd_billions else "source",
                    filings=(FilingPin(document_id=doc.id, accession=doc.accession),),
                    result_only=True,
                )
                source = "verified_followup"
                dispatch = Dispatch(delta.task, None, delta.reason, (delta.history_id,), (doc.id,),
                                    delta.usd_billions, (delivery,), strict_filing=True)
        if dispatch is None and (inventory_candidate or FACT_YEAR.search(question) or work.turn.input.clarification_id):
            try:
                work.control.before_sql()
                work.catalog = work.executor.legacy.store.catalog()
                request = scheduled_request(work, cutoff)
                if inventory_candidate:
                    inventory = bind_inventory_days(request, prepared.planning_context, work.catalog)
                if not inventory and (publication := bind_publication_lookup(prepared, work.turn, work.catalog)):
                    source = "verified_followup" if publication.history else "explicit"
                    dispatch = Dispatch(
                        publication.task, None, "verified_publication_lookup", history=publication.history,
                        report_ids=publication.report_ids, strict_filing=True,
                        unavailable_year=publication.unavailable_year,
                    )
                elif not inventory and (followup := bind_followup(prepared, work.turn, work.catalog)):
                    source = "verified_followup"
                    dispatch = Dispatch(
                        followup.task, None, followup.reason, (followup.history_id,), usd_billions=followup.usd_billions,
                    )
                elif not inventory and FACT_YEAR.search(question) and getattr(work.executor.legacy, "model", None) is None:
                    # The model-free reference executor retains its closed grammar.
                    # Never use it to infer an old metric before Supervisor planning.
                    if re.search(SCOPE, question, re.IGNORECASE) or OLD_BASIS.search(question):
                        dispatch = choose_dispatch(prepared, work.turn, work.catalog, work.executor.read_older)
                    if dispatch is None:
                        source = "resolved_annual_scope"
                        dispatch = choose_dispatch(prepared, work.turn, work.catalog, natural=True)
            except Error as exc:
                span["dependency_error"] = type(exc).__name__
        reuse = getattr(work.executor.legacy, "try_reuse", None)
        history = prepared.planning_context
        if (
            dispatch is None and inventory is None and reuse and history
            and not history.pending_clarification and prepared.table_request is None
        ):
            work.executor.legacy.record_inputs(prepared, work.trace)
            if result := reuse(prepared, work.turn, work.trace, work.control):
                span["outputs"] = {
                    "source": "verified_history", "outcome": result.outcome,
                    "history_source_turn_ids": result.source_turn_ids,
                    "planning": {"decision": "verified_history_reuse", "model_called": False},
                }
                span["state_after"] = {"result": result.outcome}
                return {"result": result}
            work.prepared = replace(prepared, reuse_checked=True)
        plan = (
            SupervisorPlan(
                source="resolved_annual_scope" if inventory.history_source_turn_id else "explicit",
                as_of=cutoff, inventory=inventory, reason="verified_inventory_days_scope",
                history_source_turn_ids=(inventory.history_source_turn_id,) if inventory.history_source_turn_id else (),
            )
            if inventory else SupervisorPlan.from_dispatch(dispatch, source, cutoff)
        )
        if use_supervisor_model(work, dispatch, inventory):
            try:
                if work.catalog is None:
                    work.control.before_sql()
                    work.catalog = work.executor.legacy.store.catalog()
                request = scheduled_request(work, cutoff)
                update, delegation, planning = propose_tasks(work, request)
                research_pins = ()
                if "supervisor_resolution" in update and delegation is None and (
                    planning["decision"] != "confirm_cutoff"
                ):
                    resolution, scope_audit = bind_research_scope(
                        update["supervisor_resolution"], request, work.prepared.planning_context,
                        work.prepared.recent_turns, work.catalog, work.executor.legacy.config.pipeline,
                    )
                    planning.update(scope_audit)
                    if scope_audit.get("research_scope") == "restore_comparison_report":
                        prior = next(t for t in work.prepared.recent_turns if t.id == scope_audit["history_turn"])
                        snapshot = prior.result.presentation
                        update["comparison_sources"] = ComparisonSources(snapshot.as_of, tuple(snapshot.citations.values()))
                    scoped, removed = prune_history_delivery(
                        resolution, request, work.prepared.planning_context,
                        work.catalog, work.executor.legacy.config.pipeline,
                    )
                    execution = getattr(scoped, "execution", None)
                    prior_quote = execution.prior_filing_quote if execution else ""
                    if scoped.research.action == "retrieve" and (
                        prior_quote or (SAME_FILING.search(question) and prepared.planning_context.latest_focus_turn_id)
                    ):
                        # Research-only, cache and repair paths must respect the same
                        # source as a Data handoff, even when both SEC editions exist.
                        scoped_request = request.with_filings(execution.filings) if execution else request
                        research_pins, _ = filing_scope(
                            scoped_request, prepared.planning_context, work.catalog, scoped.research,
                            set(scoped.intent.tickers),
                            [t for t in prepared.recent_turns if t.id in scoped.intent.history_source_turn_ids],
                            audit=planning, prior_filing_quote=prior_quote,
                        )
                        if research_pins:
                            # The retrieval gate consumes companies as well as document pins.
                            # Project the exact filing years, keeping fact years unchanged.
                            pinned = [work.catalog.by_id[key] for key in research_pins]
                            companies = [c.model_copy(update={"report_years": sorted({
                                d.fiscal_year for d in pinned if d.ticker == c.ticker
                            })}) for c in scoped.research.companies]
                            if all(c.report_years for c in companies):
                                scoped = scoped.model_copy(update={
                                    "research": scoped.research.model_copy(update={"companies": companies})
                                })
                            else:
                                research_pins = ()
                        if not research_pins:
                            planning["filing_conflict"] = True
                            scoped = clarification_plan(
                                request, ["请确认要沿用的公司、年报财年和版本。"], "unresolved_previous_filing",
                            )
                    update["supervisor_resolution"] = scoped
                    if removed:
                        planning["history_support_only_need_ids"] = removed
                        planning["delivery_need_ids"] = [need.id for need in scoped.research.needs]
                span["planning"] = planning
                if "result" in update:
                    if update["result"].error_code:
                        work.trace.data.update(status="error", error={"code": update["result"].error_code})
                    else:
                        work.trace.data.update(status=update["result"].outcome, runtime_evidence=[])
                elif delegation:
                    scoped = update["supervisor_resolution"]
                    plan = SupervisorPlan(
                        source="supervisor_model", as_of=cutoff,
                        financial=delegation.task if isinstance(delegation.task, ToolCall) else None,
                        inventory=delegation.task if isinstance(delegation.task, InventoryDaysCall) else None,
                        explanation=" ".join(n.source_quote for n in delegation.research.plan.needs)
                        if delegation.research else None,
                        reason="validated_model_assignment", history_source_turn_ids=tuple(scoped.intent.history_source_turn_ids),
                        report_document_ids=delegation.report_ids, usd_billions=delegation.usd_billions,
                        deliveries=delegation.deliveries, strict_filing=delegation.strict_filing,
                    )
                elif "supervisor_resolution" in update:
                    from_cache = planning["decision"] in {"validated_research_cache", "proposal_rejected_use_research_cache"}
                    repaired = planning["decision"] == "accepted_research_recovery"
                    plan = SupervisorPlan(
                        source="research_cache" if from_cache else "research_recovery" if repaired else "supervisor_model",
                        history_source_turn_ids=tuple(update["supervisor_resolution"].intent.history_source_turn_ids),
                        strict_filing=bool(research_pins), report_document_ids=research_pins,
                        as_of=cutoff, reason=(
                            "validated_research_cache" if from_cache else "validated_research_recovery"
                            if repaired else "validated_model_research_plan"
                        ),
                    )
            except Error as exc:
                span["dependency_error"] = type(exc).__name__
        span["outputs"] = plan.model_dump(mode="json")
        if "planning" in span:
            span["outputs"]["planning"] = span["planning"]
        span["state_before"] = {"plan": None}
        span["state_after"] = {"plan": span["outputs"]}
    return {**update, "plan": plan}


def dispatch_node(state: State, runtime: Runtime[Work]):
    work, plan = runtime.context, state["plan"]
    work.control.enter_node("supervisor")
    work.trace.operation_id = work.control.operation_id
    assignment = plan.assignment()
    independent = None
    delegation = state.get("delegation")
    if delegation and not delegation.depends_on_data:
        independent = delegation.research
    elif not delegation and assignment and assignment.research and work.catalog is not None:
        independent = prepare_independent_disclosure(
            scheduled_request(work, plan.as_of), work.catalog, work.executor.legacy.config.pipeline,
            assignment.task, assignment.research, assignment.report_ids,
        )
    with work.trace.stage("supervisor", {"plan": plan.model_dump(mode="json")}) as span:
        route = record_route(span, assignment, plan.inventory)
        if delegation:
            span["outputs"]["reason"] = plan.reason
            span["outputs"]["data_need_ids"] = list(delegation.need_ids)
            span["outputs"]["research_need_ids"] = list(delegation.research.documents) if delegation.research else []
        schedule = "single"
        reason = "single_worker"
        update: State = {"route": route, "independent": independent}
        if route == "data_then_research":
            schedule = "serial"
            reason = "research_requires_verified_data_or_scope"
            if independent:
                reason = "parallel_reader_unavailable"
                if delegation and delegation.alternate is not None:
                    reason = "data_tool_selection_required"
                elif work.executor.parallel_reader is not None:
                    work.control.enter_node("financial_data")
                    work.control.before_sql()
                    update.update(data_operation=work.control.operation_id, dispatch_parent=span["parent_id"])
                    schedule = "parallel"
                    reason = "filing_disclosure_scope_known_before_data"
        timing = {
            "schedule": schedule, "schedule_reason": reason,
            "research_dependencies": ["verified_receipt"] if route == "data_then_research" and not independent else [],
        }
        jobs = []
        if route != "research":
            jobs.append(WorkerTask(
                worker="data", task_id="data", need_ids=delegation.need_ids if delegation else
                ("inventory_days",) if plan.inventory else ("financial_amount",),
            ))
        if route != "data":
            resolved = state.get("supervisor_resolution")
            needs = (
                tuple(delegation.research.documents) if delegation and delegation.research else
                tuple(need.id for need in resolved.research.needs) if resolved else ()
            )
            jobs.append(WorkerTask(
                worker="research", task_id="research", need_ids=needs,
                depends_on=("data",) if timing["research_dependencies"] else (),
            ))
        timing["tasks"] = [job.model_dump(mode="json") for job in jobs]
        span["outputs"].update(timing)
        span["state_after"].update(timing)
    return {**update, "schedule": schedule}


def scheduled_request(work, as_of):
    request = work.prepared.request
    confirmed = request.confirmed_context
    if confirmed and confirmed.get("as_of"):
        confirmed = {**confirmed, "as_of": as_of.isoformat()}
    return request.model_copy(update={"as_of": as_of, "confirmed_context": confirmed})


def record_route(span, assignment, inventory=None):
    if inventory:
        route = "data"
        span["outputs"] = {
            "route": route, "reason": "verified_inventory_days_scope", "required": ["inventory_days"],
            "history_source_turn_ids": [inventory.history_source_turn_id] if inventory.history_source_turn_id else [],
            "tool_call": inventory.model_dump(mode="json"),
        }
    else:
        route = "research" if assignment is None else "data_then_research" if assignment.research else "data"
        span["outputs"] = {
            "route": route, "reason": assignment.reason if assignment else "ordinary_research",
            "required": (["financial_amount", "filing_explanation"] if assignment and assignment.research
                         else ["financial_amount"] if assignment else ["original_request"]),
            "history_source_turn_ids": list(assignment.history) if assignment else [],
            "tool_call": assignment.task.model_dump(mode="json") if assignment else None,
        }
    span["state_before"] = {"route": "unresolved"}
    span["state_after"] = {"route": route, "required": span["outputs"]["required"]}
    return route


def legacy_assignment(work):
    trace = work.trace
    question = work.prepared.request.question
    stage_name = "financial_tool_route"
    work.control.enter_node(stage_name)
    trace.operation_id = work.control.operation_id
    with trace.stage(stage_name, {"question": question}) as span:
        decision = None
        if re.search(SCOPE, question, re.IGNORECASE) or OLD_BASIS.search(question):
            try:
                work.control.before_sql()
                catalog = work.executor.legacy.store.catalog()
                decision = choose_dispatch(work.prepared, work.turn, catalog, work.executor.read_older)
            except Error as exc:
                span["dependency_error"] = type(exc).__name__
        record_route(span, decision)
    return decision


def comparison_requested(work, dispatch):
    return (
        work.executor.supervised and dispatch.research is not None and dispatch.task.operation == "lookup"
        and len(dispatch.task.metrics) == 1 and len(dispatch.task.targets) == 1 and dispatch.task.targets[0].year > 1900
        and bool(BARE_CHANGE_EXPLANATION.search(dispatch.research.strip()))
    )


def run_data(work, dispatch, *, reader=None, operation_id=None):
    prepared = work.prepared
    cutoff = prepared.cutoff.effective if prepared.cutoff else prepared.request.as_of
    if operation_id is None:
        work.control.enter_node("financial_data")
    work.trace.operation_id = operation_id or work.control.operation_id
    compare_previous = comparison_requested(work, dispatch)
    with work.trace.stage("financial_data", {
        "task": dispatch.task.model_dump(mode="json"), "cutoff": str(cutoff),
        "report_document_ids": list(dispatch.report_ids),
        "task_id": "data",
        "compare_previous": compare_previous,
        "calculation": compile_calculation(
            dispatch.task, dispatch.reduction, ordered_operands=dispatch.ordered_operands,
        ).model_dump(mode="json"),
        **({"unavailable_requested_year": dispatch.unavailable_year} if dispatch.unavailable_year else {}),
        **({"deliveries": [need.model_dump(mode="json") for need in dispatch.deliveries]} if dispatch.deliveries else {}),
    }) as span:
        receipt = Receipt(values=[], missing=[], error_code="financial_index_unavailable")
        try:
            read_task = comparison_read(dispatch.task) if compare_previous else dispatch.task
            if dispatch.strict_filing and not dispatch.report_ids:
                receipt = Receipt(values=[], missing=[], error_code="empty_financial_source_scope")
            else:
                facts = (reader or work.executor.read)(read_task, cutoff, list(dispatch.report_ids))
                receipt = execute_tool(
                    dispatch.task, facts, cutoff, dispatch.report_ids, compare_previous=compare_previous,
                    reduction=dispatch.reduction, ordered_operands=dispatch.ordered_operands,
                )
        except (ConnectionTimeout, QueryCanceled, TimeoutError):
            work.control.check()
            receipt = Receipt(values=[], missing=[], error_code="financial_data_timeout")
        except Error as exc:
            work.control.check()
            span["dependency_error"] = type(exc).__name__
        span["outputs"] = receipt.model_dump(mode="json")
        span["state_before"] = {"receipt": None}
        span["state_after"] = {"receipt": {"verified_results": len(receipt.values), "missing": receipt.missing,
                                           "previous_year": receipt.previous.fact_fy if receipt.previous else None,
                                           "error_code": receipt.error_code}}
    return receipt


def run_research(work, prepared, reason=None, *, independent=False):
    if reason is not None:
        plan = prepared.supervisor_resolution.research if prepared.supervisor_resolution else prepared.plan
        with work.trace.stage("financial_research", {
            "reason": reason, "question": prepared.request.question,
            "explanation_only": prepared.explanation_only,
            "need_ids": [need.id for need in plan.needs] if plan else [],
            "task_id": "research",
        }) as span:
            try:
                worker = work.executor.legacy
                if getattr(work.executor, "synthesis", None) == "evidence":
                    worker = worker.collect_evidence
                result = worker(prepared, work.turn, work.trace, work.control)
                if isinstance(result, EvidenceReceipt):
                    span["outputs"] = {"outcome": Outcome.RETRIEVED, **result.summary()}
                    span["state_before"] = {"research": None}
                    span["state_after"] = {"research": span["outputs"]}
                    work.trace.data["inputs"]["original_question"] = work.prepared.request.question
                    return result
            except (ConnectionTimeout, QueryCanceled, TimeoutError, PolicyStop) as exc:
                work.control.check()
                if not independent or (isinstance(exc, PolicyStop) and exc.outcome != Outcome.TIMEOUT):
                    raise
                result = TurnResult(outcome=Outcome.TIMEOUT, error_code="financial_research_timeout")
            failure = work.trace.data.get("error", {})
            if independent and result.outcome == Outcome.DEPENDENCY and failure.get("type") in {
                "ConnectionTimeout", "QueryCanceled", "TimeoutError",
            }:
                work.control.check()
                result = result.model_copy(update={
                    "outcome": Outcome.TIMEOUT, "error_code": "financial_research_timeout",
                })
            work.trace.data["inputs"]["original_question"] = work.prepared.request.question
            span["outputs"] = {"outcome": result.outcome, "filings": result.report_document_ids,
                               "error_code": result.error_code}
            span["state_before"] = {"research": None}
            span["state_after"] = {"research": span["outputs"]}
            return result
    return work.executor.legacy(prepared, work.turn, work.trace, work.control)


def explanation_sections(accepted, labels, documents):
    """Share a heading only for adjacent findings with identical verified scope."""
    sections = []
    previous = None
    for need, answer in accepted.items():
        scope = labels[need], documents[need]
        if scope == previous and sections[-1] == answer:
            continue
        if scope != previous:
            sections.append(f"**{labels[need]} · 财报解释**")
        sections.append(answer)
        previous = scope
    return sections


def explanation_gap_notes(gaps, labels, audit, fallback):
    """Render trusted validation reasons independently of any model-written gap descriptions."""
    messages = {
        "claim_not_delivered": "以下公司的部分解释未通过核验",
        "claim_evidence_missing": "现有证据只能支持部分解释",
        "quantified_attribution_unverified": "以下公司的量化归因缺少可核验的年报原文",
    }
    grouped = {}
    for need in gaps:
        reason = audit["required_explanation_gaps"].get(need)
        prefix = messages[reason] + "：" if reason in messages else fallback
        grouped.setdefault(prefix, {})[labels[need]] = None
    return [prefix + "、".join(names) + "。" for prefix, names in grouped.items()]


def join(work, dispatch, receipt, research, explanation=None, *, proof=None, fallback=False, independent=False,
         model_review=False, peer_status=None):
    if receipt is None:
        if work.executor.supervised:
            with work.trace.stage("financial_join", {"research_outcome": research.outcome}) as span:
                span["outputs"] = {"outcome": research.outcome, "financial_amount": "not_requested"}
                span["state_before"] = {"result": None}
                span["state_after"] = {"result": span["outputs"]}
        return research
    work.control.enter_node("financial_join")
    work.trace.operation_id = work.control.operation_id
    with work.trace.stage("financial_join", {
        "research_outcome": research.outcome if research else None,
        "data": {"values": len(receipt.values), "missing": receipt.missing, "error_code": receipt.error_code},
    }) as span:
        receipt, delivery = scoped_receipt(dispatch.deliveries, receipt, dispatch.task.operation)
        if fallback and research and research.outcome in {Outcome.ANSWERED, Outcome.PARTIAL}:
            span["outputs"] = {
                "financial_amount": "research_fallback", "outcome": research.outcome,
                "filing_explanation": research.outcome if dispatch.research else None,
            }
            if delivery:
                span["outputs"]["data_deliveries"] = delivery
            span["state_after"] = {"result": span["outputs"]}
            return research
        display = receipt_display(
            dispatch.deliveries, receipt, dispatch.task.operation,
            compared_issuers=dispatch.reason == "confirmed_metric_comparison",
        )
        data_text = render_receipt(
            receipt, usd_billions=dispatch.usd_billions, show_report=dispatch.strict_filing, display=display,
        )
        checked_text = check_displayed_results(
            dispatch.deliveries, receipt, delivery, data_text, dispatch.usd_billions,
            selected_operation=dispatch.task.operation, show_report=dispatch.strict_filing,
        )
        display_changed = checked_text != data_text
        data_text = checked_text
        if dispatch.unavailable_year:
            cutoff = work.prepared.cutoff.effective
            data_text = (
                f"截至 {cutoff}，资料库中没有可用的 FY{dispatch.unavailable_year} 年报。"
                + ("可核对的上一财年数值如下。\n\n" if receipt.values else "\n\n")
                + data_text
            )
        elif dispatch.reason == "verified_publication_lookup" and receipt.values:
            filing = receipt.values[0].operands[0]
            cutoff = work.prepared.cutoff.effective
            data_text = f"截至 {cutoff}，可使用 {filing.filed} 提交的 FY{filing.report_fy} 年报。\n\n" + data_text
        bridge = (render_cash_flow_bridge(receipt, usd_billions=dispatch.usd_billions)
                  if dispatch.research and not dispatch.reduction else None)
        if bridge:
            data_text += f"\n\n{bridge}"
        covered = ("failed" if receipt.error_code else "complete" if not receipt.missing
                   else "partial" if receipt.values else "missing")
        if covered == "complete" and any(status != "complete" for status in delivery.values()):
            covered = "partial" if receipt.values else "missing"
            data_text += "\n\n部分财务要求仍缺可核实的计算结果。"
        compare_previous = comparison_requested(work, dispatch)
        comparison_missing = compare_previous and receipt.previous is None
        research_timeout = bool(research and research.outcome == Outcome.TIMEOUT)
        data_timeout = receipt.error_code == "financial_data_timeout"
        if research and (research.outcome == Outcome.CANCELLED or (research_timeout and not independent)):
            return research
        research_ok = not dispatch.research or (research and research.outcome == Outcome.ANSWERED)
        research_text = research.answer if research else ""
        has_research = bool(research_text)
        explanation_audit = None
        research_docs = set(research.report_document_ids if research else [])
        presentation = research.presentation if research else None
        if explanation:
            evidence = proof.evidence if proof else []
            draft = (
                proof.draft if proof and research and research.outcome in {Outcome.ANSWERED, Outcome.PARTIAL} else {}
            )
            accounting_check = draft.get("accounting_check", {})
            inventory_mismatch = False
            if accounting_check.get("decision") == "inventory_component_bridge":
                from finrag.financial.accounting_answers import inventory_totals_match

                inventory_mismatch = not inventory_totals_match(accounting_check, receipt, evidence)
                if inventory_mismatch:
                    draft = {}
            accepted, gaps, statements, explanation_audit = review_explanation(
                explanation, draft, evidence, amount_comparison_verified=receipt.previous is not None,
                data_metric=dispatch.task.metric if dispatch.task.operation == "lookup" else dispatch.task.operation,
                allow_comparison=not independent and not explanation.recover_disclosure, receipt=receipt,
            )
            if inventory_mismatch:
                explanation_audit["inventory_totals_mismatch"] = True
            room_for_review = (
                work.control.model_calls < work.control.policy.max_model_calls
                and work.control.provider_calls < work.control.policy.max_provider_calls
            )
            if model_review and room_for_review and gaps and accepted and not research_timeout:
                blocked = set(explanation_audit["citation_scope_conflicts"]) | explanation_audit["required_explanation_gaps"].keys()
                candidates = [key for key in gaps if key in accepted and key not in blocked]
                if candidates:
                    try:
                        resolved = review_coverage(
                            work.prepared.request.question, explanation, draft, accepted, candidates,
                            TracedModel(work.executor.legacy.model, work.trace),
                        )
                    except (BudgetExceeded, ProviderFailure):
                        resolved = set()
                    if resolved:
                        gaps = [key for key in gaps if key not in resolved]
                        explanation_audit.update(missing=gaps, supervisor_covered_need_ids=sorted(resolved))
            labels = {
                need: "、".join(sorted({
                    ticker for task in explanation.plan.tasks if need in task.need_ids for ticker in task.tickers
                })) for need in explanation.documents
            }
            sections = explanation_sections(accepted, labels, explanation.documents)
            if gaps:
                gap_reason = "当前证据不足以完整说明：" if independent else "当前证据不足以完整说明以下公司的管理层解释："
                if research_timeout:
                    gap_reason = "财报研究超时，未能交付："
                if research and research.error_code and not research_timeout:
                    gap_reason = "财报研究未完成，未能交付："
                sections.extend(explanation_gap_notes(gaps, labels, explanation_audit, gap_reason))
            research_text = "\n\n".join(sections)
            has_research = bool(accepted)
            research_ok = not gaps
            used = set(CITATION.findall("\n".join(statements)))
            research_docs = {item["document_id"] for item in evidence if item["citation"] in used}
            if presentation:
                presentation = presentation.model_copy(update={
                    "statements": statements,
                    "citations": {key: val for key, val in presentation.citations.items() if key in used},
                }) if statements and used <= presentation.citations.keys() and not gaps else None
        # An admitted statement can still establish the gross-profit direction
        # when the financial fact index lacks the comparative row.
        if comparison_missing and dispatch.task.metric == "gross_profit" and explanation_audit:
            comparison_missing = not explanation_audit.get("verified_comparisons")
        if comparison_missing and receipt.values:
            data_text += "\n\n同一份年报的上一财年比较金额未能核实。"
        if research and research.pending:
            result = research.model_copy(update={"answer": f"{data_text}\n\n{research.answer}"})
        else:
            full = covered == "complete" and research_ok and not comparison_missing and not dispatch.unavailable_year
            if full:
                outcome = Outcome.ANSWERED
            elif receipt.values or has_research:
                outcome = Outcome.PARTIAL
            elif data_timeout or research_timeout:
                outcome = Outcome.TIMEOUT
            elif receipt.error_code:
                outcome = Outcome.DEPENDENCY
            else:
                outcome = Outcome.INSUFFICIENT
            fiscal_scope = ResolvedIntent(
                question=work.prepared.request.question[:1600],
                tickers=sorted({t.ticker for t in dispatch.task.targets}),
                fact_years=sorted({t.year for t in dispatch.task.targets} | (
                    {dispatch.unavailable_year} if dispatch.unavailable_year else set()
                )),
                metric=dispatch.task.annual_metric, business_scope="consolidated",
                formula=dispatch.reduction or (dispatch.task.operation if dispatch.task.operation != "lookup" else None),
                unit=display_unit(receipt, dispatch.usd_billions),
                history_source_turn_ids=list(dispatch.history),
            )
            if peer_status == "tie":
                extra = "两家公司金额相同，无法唯一选出一家做后续解释。"
            elif peer_status == "period_tie":
                extra = "两个财年结果相同，无法唯一选出一个财年。"
            elif peer_status == "unverified_explanation":
                extra = "已保留核算结果。本轮未能提供通过核验的财报解释。"
            elif peer_status == "period_unavailable":
                extra = "现有证据无法确认应解释的财年。"
            elif peer_status and peer_status not in {"verified_peer", "verified_period"}:
                extra = "无法核对比较结果和年报范围，因此未选择公司做后续解释。"
            else:
                extra = research_text or ("财报解释未能交付。" if dispatch.research else "")
            result = (research or TurnResult(outcome=outcome)).model_copy(update={
                "answer": "\n\n".join(part for part in (data_text, extra) if part),
                "outcome": outcome, "resolved_question": work.prepared.request.question,
                "resolved_intent": fiscal_scope, "route": "financial_tools",
                "prompt_id": "decimal-v1", "pending_action": "clear",
                "presentation": presentation,
                "source_turn_ids": list(dict.fromkeys([*dispatch.history, *(research.source_turn_ids if research else [])])),
                "error_code": receipt.error_code or (research.error_code if research else None),
                **({"disclosure_as_of": work.prepared.cutoff.effective}
                   if work.executor.supervised and receipt.values and work.prepared.cutoff
                   and not work.prepared.cutoff.needs_clarification else {}),
                "report_document_ids": sorted(
                    research_docs | {f.document_id for row in receipt.values for f in row.operands}
                ),
            })
        paired_lookup = (dispatch.task.operation == "lookup" and len(receipt.values) == 2
                         and not independent and explanation and research_ok and research_docs
                         and len(fiscal_scope.fact_years) == 1)
        if (result.outcome == Outcome.ANSWERED and not result.error_code and covered == "complete"
                and (peer_status == "verified_peer" or paired_lookup
                     or any(d.operation == "issuer_comparison" for d in dispatch.deliveries))):
            result.peer_order = verified_order(receipt)
            if result.peer_order and explanation and research_docs and work.catalog:
                owners = {work.catalog.by_id[key].ticker if key in work.catalog.by_id else None
                          for key in research_docs}
                if len(owners) == 1 and owners <= {result.peer_order.higher.ticker, result.peer_order.lower.ticker}:
                    result.peer_order.explained_issuer = next(iter(owners))
        research_status = research.outcome if research else None
        if explanation_audit is not None:
            if research_ok:
                research_status = Outcome.ANSWERED
            elif explanation_audit["accepted"]:
                research_status = Outcome.PARTIAL
            elif research_status in {Outcome.ANSWERED, Outcome.PARTIAL}:
                research_status = Outcome.INSUFFICIENT
        span["outputs"] = {
            "financial_amount": covered, "filing_explanation": research_status, "outcome": result.outcome,
        }
        if result.peer_order:
            span["outputs"]["verified_order"] = result.peer_order.model_dump(mode="json")
        if delivery:
            span["outputs"]["data_deliveries"] = delivery
            span["outputs"]["data_outputs"] = {d.need_id: list(d.outputs) for d in dispatch.deliveries}
            span["outputs"]["display_filtered"] = display_changed
        if dispatch.unavailable_year:
            span["outputs"]["publication_fallback"] = {"unavailable_requested_year": dispatch.unavailable_year,
                                                        "selected_fact_year": dispatch.task.targets[0].year}
        if compare_previous:
            span["outputs"]["annual_amount_comparison"] = "unverified" if comparison_missing else "source_verified"
        if bridge:
            span["outputs"]["cash_flow_bridge"] = "source_verified"
        if independent:
            span["outputs"]["workers"] = {
                "data": "timeout" if data_timeout else covered,
                "research": "timeout" if research_timeout else research_status,
            }
        if explanation_audit is not None:
            span["outputs"]["explanation_validation"] = explanation_audit
        span["state_before"] = {"result": None}
        span["state_after"] = {"result": span["outputs"]}
        return result


def data_node(state: State, runtime: Runtime[Work]):
    work, plan = runtime.context, state["plan"]
    if not (task := plan.inventory):
        assignment = plan.assignment()
        delegation = state.get("delegation")
        if not delegation or delegation.alternate is None:
            return {"receipt": run_data(work, assignment)}
        work.control.enter_node("financial_data_select")
        work.trace.operation_id = work.control.operation_id
        with work.trace.stage("financial_data_select", {
            "objective": delegation.objective, "need_ids": list(delegation.need_ids),
            "choices": [choice.model_dump(mode="json") for choice in (delegation.task, delegation.alternate)],
        }) as span:
            known = choose_dispatch(work.prepared, work.turn, work.catalog, natural=True) if work.catalog else None
            if known and known.research is None and known.task in (delegation.task, delegation.alternate):
                chosen, selection_source = known.task, "explicit_request"
            else:
                chosen, selection_source = select_tool(delegation, TracedModel(work.executor.legacy.model, work.trace)), "model"
            span["outputs"] = {"selected_tool": chosen.model_dump(mode="json") if chosen else None,
                               "source": selection_source}
            span["state_before"] = {"selected_tool": None}
            span["state_after"] = span["outputs"]
        if chosen is None:
            return {"receipt": Receipt(values=[], missing=["data_tool_selection_unresolved"])}
        if chosen == delegation.alternate:
            assignment = replace(assignment, task=chosen, deliveries=delegation.alternate_deliveries)
        return {"selected_dispatch": assignment, "receipt": run_data(work, assignment)}
    request = scheduled_request(work, plan.as_of)
    work.control.enter_node("financial_data")
    work.trace.operation_id = work.control.operation_id
    call = task.model_dump(mode="json")
    with work.trace.stage("financial_data", {"task": call, "task_id": "data"}) as span:
        try:
            result, evidence, generation = run_inventory_days(task, request, work.executor.legacy.store, work.catalog)
        except (ConnectionTimeout, QueryCanceled, TimeoutError):
            work.control.check()
            result, evidence, generation = unavailable(task, request, "financial_data_timeout")
        except Error as exc:
            work.control.check()
            span["dependency_error"] = type(exc).__name__
            result, evidence, generation = unavailable(task, request, "financial_index_unavailable")
        span["outputs"] = {"outcome": result.outcome, "arithmetic_audit": generation["arithmetic_audit"]}
        span["state_before"] = {"inventory_result": None}
        span["state_after"] = {"inventory_result": span["outputs"]}
    work.trace.data.update(generation=generation, runtime_evidence=evidence)
    return {"inventory_result": result}


def parallel_data_node(state: State, runtime: Runtime[Work]):
    work = runtime.context
    # The parent already charged this branch's one node and logical DB read.
    # Only Research can use the parent's provider budget or mutate its trace.
    parent = work.control
    control = RunControl(
        parent.run_id, parent.policy, cancelled=parent.cancelled, clock=parent.clock,
        sql_limit=1, provider_calls_enabled=False,
    )
    control.started = parent.started
    trace = Trace(work.turn.id, {})
    with bind_control(control):
        receipt = run_data(
            replace(work, trace=trace, control=control), state["plan"].assignment(),
            reader=work.executor.parallel_reader, operation_id=state["data_operation"],
        )
    stages = trace.data["stages"]
    for stage in stages:
        stage["parent_id"] = state["dispatch_parent"]
        stage["worker"] = "data"
        stage["buffered"] = True
    return {"receipt": receipt, "data_stages": stages}


def authorized_assignment(state: State):
    """Rebuild the selected contract from the Supervisor's approved choices."""
    primary = state["plan"].assignment()
    chosen = state.get("selected_dispatch")
    if chosen is None or chosen == primary:
        return primary
    delegation = state.get("delegation")
    if primary and delegation and delegation.alternate and delegation.alternate_deliveries:
        alternate = replace(primary, task=delegation.alternate, deliveries=delegation.alternate_deliveries)
        if chosen == alternate and primary.task == delegation.task and primary.deliveries == delegation.deliveries:
            return alternate
    return None


def pinned_research_allowed(assignment, resolved, catalog, as_of):
    """Allow an empty lookup to use the original plan only inside the exact filing pin."""
    if not resolved or not catalog or assignment.research or len(assignment.report_ids) != 1:
        return False
    plan = resolved.research
    if (plan.action != "retrieve" or plan.period_basis != "report_fy" or plan.as_of != as_of
            or len(plan.companies) != 1 or not assignment.deliveries
            or {need.id for need in plan.needs} != {d.need_id for d in assignment.deliveries}):
        return False
    company, = plan.companies
    return ({t.ticker for t in assignment.task.targets} == {company.ticker}
            and set(catalog.documents(company, as_of)) == set(assignment.report_ids))


def verified_fallback_sources(assignment, result, evidence, catalog, as_of):
    return verified_report_sources(assignment.report_ids, result, evidence, catalog, as_of)


def verified_report_sources(pins, result, evidence, catalog, as_of):
    if len(pins) != 1 or not evidence or set(result.report_document_ids) != set(pins):
        return False
    if not matches_filing(pins[0], evidence, catalog, as_of):
        return False
    cited = set(CITATION.findall(result.answer or ""))
    labels = {row.get("citation") for row in evidence}
    return bool(cited) and len(labels) == len(evidence) and cited <= labels


def review_data_node(state: State, runtime: Runtime[Work]):
    work, plan = runtime.context, state["plan"]
    if task := plan.inventory:
        return review_inventory_result(work, state["inventory_result"], task)
    receipt = state["receipt"]
    buffered = state.get("data_stages", [])
    for stage in buffered:
        work.trace.data["stages"].append(stage)
        work.trace.emit("stage_finished", stage)
    if buffered:
        work.trace.data["stages"].sort(key=lambda stage: stage["started_at"])
    work.control.enter_node("financial_review_data")
    work.trace.operation_id = work.control.operation_id
    selected = authorized_assignment(state)
    assignment = selected or plan.assignment()
    valid = selected is not None and valid_receipt(
        assignment.task, receipt, plan.as_of, assignment.report_ids,
        compare_previous=comparison_requested(work, assignment), reduction=assignment.reduction,
        ordered_operands=assignment.ordered_operands,
    )
    if not valid:
        receipt = Receipt(values=[], missing=[], error_code="invalid_financial_receipt")
    fallback = (
        plan.source in {"resolved_annual_scope", "supervisor_model"} and not receipt.values and not receipt.error_code
        and bool(receipt.missing) and all(
            note == "data_tool_selection_unresolved" or note.endswith("no_eligible_fact") for note in receipt.missing
        )
        and (not assignment.strict_filing or (
            all(note.endswith("no_eligible_fact") for note in receipt.missing)
            and pinned_research_allowed(assignment, state.get("supervisor_resolution"), work.catalog, plan.as_of)
        ))
    )
    research_receipt, _ = scoped_receipt(assignment.deliveries, receipt, assignment.task.operation)
    explanation = state.get("independent")
    if explanation and (state["schedule"] == "parallel" or not fallback):
        amounts = delivered_amounts(assignment.task, research_receipt, complete=False) or {}
        explanation = bind_explanation_amounts(explanation, amounts)
        # Both branches already ran on the parallel path. The filing result can stand alone.
        fallback = False
    elif delegation := state.get("delegation"):
        if delegation.research and valid and not fallback:
            explanation = bind_explanation_amounts(
                delegation.research, delivered_amounts(assignment.task, research_receipt, complete=False) or {},
            )
    elif assignment.research and work.catalog is not None and valid:
        explanation = prepare_explanation(
            scheduled_request(work, plan.as_of), work.catalog, work.executor.legacy.config.pipeline, assignment.task,
            research_receipt, assignment.research, assignment.report_ids,
        )
    peer_request = peer_status = None
    if fallback:
        explanation = None
    elif (delegation := state.get("delegation")) and delegation.select_peer:
        select = period_explanation if delegation.select_period else ranked_explanation
        explanation, peer_request, peer_status = select(
            delegation.research, research_receipt, delegation.select_peer, work.catalog,
            work.executor.legacy.config.pipeline,
        )
    with work.trace.stage("financial_review_data", {
        "task": assignment.task.model_dump(mode="json"), "value_count": len(state["receipt"].values),
        "cutoff": str(plan.as_of), "report_document_ids": list(assignment.report_ids),
        "previous_year": state["receipt"].previous.fact_fy if state["receipt"].previous else None,
    }) as span:
        span["state_before"] = {"verified_receipt": None, "explanation": None}
        span["outputs"] = {
            "receipt_valid": valid, "dispatch_authorized": selected is not None, "research_fallback": fallback,
            "pinned_fallback": fallback and assignment.strict_filing,
            "handoff": explanation.trace() if explanation else None,
            "peer_status": peer_status,
            "selected_issuer": explanation.plan.companies[0].ticker if peer_request else None,
        }
        span["state_after"] = {
            "verified_receipt": {"value_count": len(receipt.values), "error_code": receipt.error_code},
            "explanation": span["outputs"]["handoff"], "research_fallback": fallback,
        }
    return {"verified_receipt": receipt, "explanation": explanation, "research_fallback": fallback,
            "peer_request": peer_request, "peer_status": peer_status}


def review_inventory_result(work, result, task):
    work.control.enter_node("financial_review_data")
    work.trace.operation_id = work.control.operation_id
    intent = result.resolved_intent
    valid = result.outcome == Outcome.INSUFFICIENT or (
        result.outcome == Outcome.ANSWERED and intent is not None and result.presentation is not None
        and intent.tickers == [task.ticker] and tuple(intent.fact_years) == task.fact_years
        and intent.formula == task.formula and intent.business_scope == task.scope and intent.unit == "days"
        and intent.history_source_turn_ids == ([task.history_source_turn_id] if task.history_source_turn_id else [])
        and result.presentation.as_of == task.as_of and bool(result.citation_map)
    )
    if not valid:
        result, evidence, generation = unavailable(task, scheduled_request(work, task.as_of), "invalid_financial_receipt")
        work.trace.data.update(runtime_evidence=evidence, generation=generation)
    with work.trace.stage("financial_review_data", {"task": task.model_dump(mode="json")}) as span:
        span["outputs"] = {"receipt_valid": valid, "outcome": result.outcome, "research_fallback": False}
        span["state_before"] = {"verified_inventory_result": None}
        span["state_after"] = {"verified_inventory_result": span["outputs"]}
    return {"inventory_result": result, "research_fallback": False}


def research_node(state: State, runtime: Runtime[Work]):
    work = runtime.context
    reason = "existing_scope_and_research"
    if state.get("research_fallback"):
        reason = "no_verified_fact"
    elif state["plan"].explanation:
        reason = "requested_filing_explanation"
    elif state["plan"].source == "research_recovery":
        reason = "validated_research_recovery"
    prepared = work.prepared
    explanation = None if state.get("research_fallback") else state.get("explanation") or state.get("independent")
    resolved = state.get("supervisor_resolution")
    if peer_request := state.get("peer_request"):
        reason = "verified_peer_explanation"
        if explanation.recover_disclosure:
            # The selector has already validated this exact projected plan.
            documents = frozenset().union(*explanation.documents.values())
            peer_request = peer_request.within_documents(documents).with_checked_plan(
                work.catalog, explanation.plan, work.executor.legacy.config.pipeline,
            )
        prepared = replace(prepared, request=peer_request, plan=explanation.plan, supervisor_resolution=None,
                           planning_context=None, explanation_only=True)
    elif resolved:
        if explanation:
            resolved = resolved.model_copy(update={"research": explanation.plan})
        prepared = replace(prepared, supervisor_resolution=resolved, explanation_only=bool(explanation),
                           comparison_sources=None if explanation else state.get("comparison_sources"))
    elif explanation:
        prepared = replace(prepared, plan=explanation.plan, planning_context=None, explanation_only=True)
    if (execution := getattr(resolved, "execution", None)) and execution.filings and not peer_request:
        prepared = replace(prepared, request=prepared.request.with_filings(execution.filings))
    if explanation and explanation.research_focus:
        prepared = replace(prepared, request=prepared.request.with_research_focus(
            explanation.research_focus, metric=explanation.metric,
        ))
    # A peer rewrite can remove the user's source wording. Carry the authorized
    # documents independently of the worker question, including on fallback.
    pins = ()
    if explanation:
        documents = frozenset().union(*explanation.documents.values())
        prepared = replace(prepared, request=prepared.request.within_documents(documents))
    elif state["plan"].strict_filing and state["plan"].financial is None:
        pins = state["plan"].report_document_ids
    elif state.get("research_fallback") and (assignment := authorized_assignment(state)) and assignment.strict_filing:
        pins = assignment.report_ids
    if pins:
        prepared = replace(prepared, request=prepared.request.within_documents(pins))
    start_nodes = work.control.node_count
    result = run_research(work, prepared, reason, independent=state.get("independent") is not None)
    packet = result if isinstance(result, EvidenceReceipt) else None
    if packet:
        result = packet.status
        if pins and (len(pins) != 1 or not matches_filing(pins[0], packet.passages, work.catalog, state["plan"].as_of)):
            result = TurnResult(outcome=Outcome.INSUFFICIENT, error_code="unverified_filing_fallback")
            packet = None
            work.trace.data.update(runtime_evidence=[], generation={})
    elif pins:
        stage = "financial_fallback_sources" if state.get("research_fallback") else "research_history_sources"
        with work.trace.stage(stage, {"pins": list(pins)}) as span:
            verified = verified_report_sources(
                pins, result, work.trace.data.get("runtime_evidence"), work.catalog, state["plan"].as_of,
            )
            span["outputs"] = {"accepted": verified}
            if not verified and result.outcome in {Outcome.ANSWERED, Outcome.PARTIAL}:
                result = TurnResult(outcome=Outcome.INSUFFICIENT, error_code="unverified_filing_fallback")
                work.trace.data.update(runtime_evidence=[], generation={})
    update: State = {"research": result, "research_nodes": work.control.node_count - start_nodes}
    if getattr(work.executor, "synthesis", None) == "evidence":
        update["evidence_receipt"] = packet
        if prepared.explanation_only:
            update["research_proof"] = ResearchProof({}, list(packet.passages) if packet else [])
        return update
    if prepared.explanation_only:
        update["research_proof"] = ResearchProof(
            work.trace.data.get("generation", {}),
            work.trace.data.get("runtime_evidence", []),
        )
    return update


def finalize_response(state: State, runtime: Runtime[Work]):
    if state["plan"].inventory:
        work, result = runtime.context, state["inventory_result"]
        work.control.enter_node("financial_join")
        work.trace.operation_id = work.control.operation_id
        with work.trace.stage("financial_join", {"data_outcome": result.outcome}) as span:
            span["outputs"] = {
                "outcome": result.outcome,
                "inventory_days": "complete" if result.outcome == Outcome.ANSWERED else "missing",
            }
            span["state_before"] = {"result": None}
            span["state_after"] = {"result": span["outputs"]}
        return {"result": result}
    selected = authorized_assignment(state)
    if state.get("selected_dispatch") and selected is None:
        return {"result": TurnResult(outcome=Outcome.INVALID, error_code="unauthorized_data_dispatch")}
    return {"result": join(
        runtime.context, selected,
        state.get("verified_receipt"), state.get("research"),
        state.get("explanation"), proof=state.get("research_proof"), fallback=state.get("research_fallback", False),
        independent=state.get("independent") is not None,
        model_review=state["plan"].source == "supervisor_model" and not state.get("delivery"),
        peer_status=state.get("peer_status"),
    )}


def _model_step(work, delivery, *, review=False, feedback=None):
    request = delivery.request(review=review, feedback=feedback)
    with work.trace.stage(request["purpose"], {"feedback": feedback.model_dump() if feedback else None}) as span:
        model = TracedModel(work.executor.legacy.model, work.trace)
        try:
            response = model.generate(**request)
            result = delivery.parse(response, review=review)
        except (BudgetExceeded, ProviderFailure, PlanRejected, ValidationError) as exc:
            span["outputs"] = {"fallback": type(exc).__name__}
            return None
        span["outputs"] = result.model_dump() if review else result
        return result


def _write_evidence(work, delivery):
    """No Worker draft is available. Only a rejected claim contract can trigger a repair."""
    from finrag.answering.claims import REPAIR

    model = TracedModel(work.executor.legacy.model, work.trace)
    correction = None
    # Leave the final checks enough room even when the answer call cannot be admitted.
    if work.control.node_count + 2 > work.control.policy.max_nodes:
        return None
    work.control.enter_node("answer")
    work.trace.operation_id = work.control.operation_id
    with bind_control(work.control), work.trace.stage(
        "supervisor_evidence_write", {"source": "verified_data_and_passages"},
    ) as span:
        checks = []
        for attempt in range(1 + work.control.policy.max_schema_repairs):
            if not _room(work, 1):
                span["outputs"] = {"claim_checks": checks, "fallback": "model_budget"}
                return None
            try:
                if attempt:
                    work.control.repair("supervisor_evidence")
                reply = model.generate(**delivery.evidence_request(correction=correction))
                checks.append([])
                draft = delivery.parse_evidence(reply, checks[-1])
            except PlanRejected as exc:
                if attempt or not work.control.policy.max_schema_repairs:
                    span["outputs"] = {"claim_checks": checks, "fallback": str(exc)}
                    return None
                correction = {"error": str(exc), "instruction": REPAIR}
                continue
            except PolicyStop as exc:
                if exc.outcome != Outcome.BUDGET:
                    raise
                span["outputs"] = {"claim_checks": checks, "fallback": "request_budget"}
                return None
            except (ProviderFailure, BudgetExceeded) as exc:
                span["outputs"] = {"claim_checks": checks, "fallback": type(exc).__name__}
                return None
            span["outputs"] = {"claim_checks": checks, **draft, "repaired": bool(attempt)}
            return draft


def write_evidence(state, work):
    """Consume a retrieval receipt once, after the Supervisor has collected all required workers."""
    packet = state.get("evidence_receipt")
    if not packet:
        return {}
    research = packet.status
    update = {"evidence_receipt": None}
    if not state.get("explanation") or state.get("research_fallback"):
        with work.trace.stage("supervisor_research_answer", packet.summary()) as span:
            result = work.executor.legacy.write_from_evidence(packet, work.turn, work.trace, work.control, work.catalog)
            span["outputs"] = {"outcome": result.outcome}
        if packet.prepared.explanation_only:
            update["research_proof"] = ResearchProof(work.trace.data.get("generation", {}), list(packet.passages))
        return {**update, "research": result}

    delivery = prepare_delivery(state, work, authorized_assignment(state), evidence_only=True)
    draft = _write_evidence(work, delivery) if delivery else None
    if not draft:
        # Do not substitute a stale draft or attach unsupported snippets to verified amounts.
        return {**update, "research": research.model_copy(update={
            "outcome": Outcome.INSUFFICIENT, "answer": "", "report_document_ids": [],
        }), "research_proof": ResearchProof({}, []), "delivery": delivery}

    section, = draft["structured_answer"]["sections"]
    outcome = {"supported": Outcome.ANSWERED, "partial": Outcome.PARTIAL, "missing": Outcome.INSUFFICIENT}
    research = research.model_copy(update={
        "answer": section["answer"], "outcome": outcome[section["status"]],
        "report_document_ids": sorted({e["document_id"] for e in packet.passages}),
        "prompt_id": "supervisor-evidence-v1",
    })
    return {**update, "research": research, "research_proof": ResearchProof(draft, list(packet.passages)),
            "explanation": replace(state["explanation"], research_focus={}), "delivery": delivery}


def critic_node(state: State, runtime: Runtime[Work]):
    """The reviewer cannot write an answer or replace worker state."""
    return {"feedback": _model_step(runtime.context, state["delivery"], review=True)}


def supervise(state: State, runtime: Runtime[Work], *, check=None, commit=None):
    """Collect typed worker results, request a dependency or review, and finalize exactly once."""
    work = runtime.context
    update = {}
    if ("receipt" in state and "verified_receipt" not in state) or "inventory_result" in state:
        update = review_data_node(state, runtime)
        state = {**state, **update}
        dependent = state["route"] == "data_then_research" or state["research_fallback"]
        unavailable = state.get("peer_status") and not state.get("peer_request")
        if dependent and state["schedule"] != "parallel" and not unavailable:
            return update
    if check and "delivery" not in state:
        update.update(check(state, runtime))
        if "result" in update:
            return update
        state = {**state, **update}

    mode = getattr(work.executor, "synthesis", "legacy")
    delivery = state.get("delivery")
    if mode in {"direct", "critic"} and not delivery and state.get("explanation"):
        delivery = prepare_delivery(state, work, authorized_assignment(state))
        if delivery:
            update["delivery"] = delivery
            if mode == "critic" and _room(work, 2):
                return update
    if mode in {"direct", "critic"} and delivery and _room(work, 1):
        draft = _model_step(work, delivery, feedback=state.get("feedback"))
        if draft:
            proof = replace(state["research_proof"], draft=draft)
            handoff = replace(state["explanation"], research_focus={})
            state = {**state, "research_proof": proof, "explanation": handoff}
    update.update(finalize_response({**update, **state}, runtime))
    if commit:
        commit(state, update["result"], runtime)
    return update


def _room(work, calls):
    control = work.control
    return (control.model_calls + calls <= control.policy.max_model_calls
            and control.provider_calls + calls <= control.policy.max_provider_calls)


def next_step(state: State):
    if "result" in state:
        return END
    return "critic" if state.get("delivery") else "research"


def dispatch_workers(state: State):
    if state["schedule"] == "parallel":
        return ["parallel_data", "parallel_research"]
    return "research" if state["route"] == "research" else "data"


@lru_cache(maxsize=1)
def compile_supervisor():
    graph = StateGraph(State, context_schema=Work)
    graph.add_node("plan", plan_node)
    graph.add_edge(START, "plan")
    graph.add_conditional_edges("plan", lambda state: END if "result" in state else "dispatch", [END, "dispatch"])
    return connect_workers(graph).compile(name="financial_supervisor")


def connect_workers(graph, *, check=None, commit=None):
    """Keep the synchronization barrier on the edge. Only the Supervisor can publish."""
    def supervisor(state: State, runtime: Runtime[Work]):
        return supervise(state, runtime, check=check, commit=commit)

    graph.add_node("dispatch", dispatch_node)
    graph.add_node("data", data_node)
    graph.add_node("parallel_data", parallel_data_node)
    graph.add_node("parallel_research", research_node)
    graph.add_node("research", research_node)
    graph.add_node("supervisor", supervisor, input_schema=graph.state_schema)
    graph.add_node("critic", critic_node)
    graph.add_conditional_edges("dispatch", dispatch_workers, ["research", "data", "parallel_data", "parallel_research"])
    graph.add_edge(["parallel_data", "parallel_research"], "supervisor")
    for source in ("data", "research", "critic"):
        graph.add_edge(source, "supervisor")
    graph.add_conditional_edges("supervisor", next_step, ["research", "critic", END])
    return graph


def record_report_basis(work, result):
    """Commit a single explicitly requested comparative column, never the answer text."""
    from finrag.agent.comparison_memory import column_directive

    question = work.turn.input.raw_message
    intent = result.resolved_intent
    if (result.comparison_definition or result.baseline_mutation or result.error_code
            or result.outcome != Outcome.ANSWERED or not result.answer.strip()
            or not intent or len(intent.tickers) != 1 or len(intent.fact_years) != 1
            or not consolidated_scope(intent.business_scope) or intent.business_members
            or not result.disclosure_as_of or len(result.report_document_ids) != 1
            or work.turn.input.comparison_patch or not work.catalog):
        return
    year = column_directive(question)
    if (year is None or intent.fact_years != [year] or quoted_metrics(question) != {intent.metric}
            or work.catalog.mentions(question) != set(intent.tickers)):
        return
    named, excluded, _ = literal_versions(normalized_forms(question), work.catalog.companies, ())
    doc = work.catalog.by_id.get(result.report_document_ids[0])
    if (not doc or doc.ticker != intent.tickers[0] or doc.filed_at > str(result.disclosure_as_of)
            or doc.fiscal_year < year or excluded or set(named) != {doc.fiscal_year}):
        return
    if result.route != "financial_tools":
        pins = result.presentation.citations if result.presentation else {}
        if not pins or any(pin.document_id != doc.id or pin.document_hash != doc.sha256 for pin in pins.values()):
            return
    result.comparison_definition = ComparisonBasis(
        ticker=doc.ticker, metric=intent.metric, base_fiscal_year=year, presentation="reported",
        business_scope=intent.business_scope, source_document_id=doc.id, unit=intent.unit,
    )


class FinancialTurnExecutor:
    def __init__(self, legacy, *, supervised=False, read_older=None, parallel_reader=None, strict_opening=False,
                 short_policy=None, synthesis="legacy"):
        if synthesis == "evidence" and short_policy != "bounded":
            raise ValueError("evidence_requires_bounded_supervisor")
        if synthesis not in {"legacy", "direct", "critic", "evidence"} or (not supervised and synthesis != "legacy"):
            raise ValueError("invalid_supervisor_synthesis")
        self.synthesis = synthesis
        if short_policy is not None and (not supervised or strict_opening or short_policy not in {"bounded", "single"}):
            raise ValueError("invalid_short_dialogue_experiment")
        self.short_policy = short_policy
        if strict_opening and not supervised:
            raise ValueError("strict_opening_requires_supervisor")
        self.strict_opening = strict_opening
        self.legacy, self.supervised, self.read_older = legacy, supervised, read_older
        self.parallel_reader = parallel_reader

    def read(self, task, cutoff, report_ids):
        return read_facts(self.legacy.store, task, cutoff, report_ids)

    def __call__(self, prepared, turn, trace, control):
        work = Work(self, prepared, turn, trace, control)
        if self.short_policy:
            from finrag.financial.staged import run_short_dialogue

            return run_short_dialogue(work, adaptive=self.short_policy == "bounded")
        if self.strict_opening and turn.sequence == 1:
            from finrag.financial.staged import strict_opening

            return strict_opening(work)
        if self.supervised:
            result = compile_supervisor().invoke({}, context=work)["result"]
            record_report_basis(work, result)
            return result
        decision = legacy_assignment(work)
        receipt = run_data(work, decision) if decision else None
        research = run_research(work, prepared, "requested_filing_explanation" if decision else None) if (
            decision is None or decision.research
        ) else None
        return join(work, decision, receipt, research)
