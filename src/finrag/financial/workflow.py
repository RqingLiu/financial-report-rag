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

from finrag.agent.conversation_history import HistoryRecovery
from finrag.agent.conversation_layers import bound_recent_context, later_correction
from finrag.agent.conversation_planning import (
    ConversationPlan,
    early_conversation_decision,
    plan_conversation_request,
    validate_conversation_plan,
)
from finrag.agent.planner import Catalog, Contract, PlanRejected
from finrag.agent.policy import PolicyStop, RunControl, bind_control
from finrag.agent.scope import FACT_YEAR, alias_spans, explicit_fiscal_years
from finrag.agent.scope_gate import standalone_scope_reply
from finrag.agent.state import ConversationTurn, Outcome, ResolvedIntent, TurnResult
from finrag.answering.inventory_days import (
    InventoryDaysCall,
    bind_inventory_days,
    inventory_days_requested,
)
from finrag.core.config import ROOT
from finrag.core.tracing import Trace
from finrag.financial.data_agent import select_tool
from finrag.financial.explanation import (
    CITATION,
    ExplanationHandoff,
    bind_explanation_amounts,
    delivered_amounts,
    prepare_explanation,
    prepare_independent_disclosure,
    review_explanation,
)
from finrag.financial.inventory_turnover import run_inventory_days, unavailable
from finrag.financial.store import read_facts
from finrag.financial.supervisor_skill import (
    DataProposal,
    Delegation,
    SupervisorSkill,
    WorkerTask,
    review_coverage,
    validate_delegation,
)
from finrag.financial.tools import (
    Receipt,
    Target,
    ToolCall,
    comparison_read,
    display_unit,
    execute_tool,
    render_receipt,
    valid_receipt,
)
from finrag.providers.llm import BudgetExceeded, ProviderFailure
from finrag.providers.traced import TracedModel

if TYPE_CHECKING:
    from finrag.agent.conversation import PreparedTurn

ALIASES = {
    "revenue": r"(?:营收|总收入|净收入|收入|(?:net )?revenue)",
    "gross_profit": r"(?:毛利润?|gross profit)",
    "net_income": r"(?:净利润|净收益|net income)",
    "operating_cash_flow": r"(?:经营现金流|operating cash flow)",
    "cash_ppe": r"(?:现金购建固定资产支出|cash ppe purchases)",
    "inventory": r"(?:期末库存|期末存货|ending inventory)",
    "gross_margin": r"(?:毛利率|gross margin)",
    "fcf": r"(?:自由现金流(?:代理值)?|free cash flow(?: proxy)?)",
}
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
        or intent.metric not in ALIASES.keys() - {"gross_margin", "fcf"}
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
    if selected_operation in {"yoy", "difference"} and metric in {"gross_margin", "fcf"}:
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
    source: Literal["explicit", "resolved_annual_scope", "supervisor_model", "research"]
    as_of: date
    financial: ToolCall | None = None
    inventory: InventoryDaysCall | None = None
    explanation: str | None = None
    reason: str
    history_source_turn_ids: tuple[str, ...] = ()
    report_document_ids: tuple[str, ...] = ()
    usd_billions: bool = False

    @classmethod
    def from_dispatch(cls, dispatch, source, cutoff):
        if dispatch is None:
            return cls(source="research", as_of=cutoff, reason="use_existing_scope_and_research_planner")
        return cls(
            source=source, as_of=cutoff, financial=dispatch.task, explanation=dispatch.research, reason=dispatch.reason,
            history_source_turn_ids=dispatch.history, report_document_ids=dispatch.report_ids,
            usd_billions=dispatch.usd_billions,
        )

    def assignment(self):
        if self.financial is None:
            return None
        return Dispatch(
            self.financial, self.explanation, self.reason, self.history_source_turn_ids, self.report_document_ids,
            self.usd_billions,
        )


class State(TypedDict, total=False):
    plan: SupervisorPlan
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
    research_proof: "ResearchProof"
    explanation: ExplanationHandoff | None
    research_fallback: bool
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
        and context and not inventory and (not dispatch or dispatch.research)
        and not prepared.plan and not prepared.presentation_prior
        and not prepared.period_lookup and not prepared.customer_disclosure and not prepared.cash_flow_basis
        and not prepared.table_request and not prepared.comparison_reuse and not work.turn.input.comparison_patch
        and not (prepared.cutoff and prepared.cutoff.needs_clarification)
        and not context.pending_clarification and context.comparison_status == "inactive"
        and not HistoryRecovery.applies(question) and not standalone_scope_reply(question)
    )


def fill_verified_assignment(resolved, request, known, catalog, config):
    """Use a source-bound tool when the model omitted it and the task quotes agree."""
    if not known or getattr(resolved, "data", None) is not None or resolved.research.action != "retrieve":
        return None
    numerical_quote = request.question
    if known.research:
        numerical_quote, found, _ = request.question.rpartition(known.research)
        if not found:
            return None
    data_needs = [need.id for need in resolved.research.needs if need.source_quote in numerical_quote]
    claimed = set(data_needs)
    if not 1 <= len(claimed) <= 6 or any(
        need.id not in claimed and (not known.research or need.source_quote not in known.research)
        for need in resolved.research.needs
    ):
        return None
    independent = known.research and prepare_independent_disclosure(
        request, catalog, config, known.task, known.research, known.report_ids,
    )
    return DataProposal(
        tool=known.task, need_ids=data_needs, research_depends_on_data=not independent,
        display="usd_billions" if known.usd_billions else "source",
    )


def propose_tasks(work, request, verified_assignment):
    prepared, legacy = work.prepared, work.executor.legacy
    context, _ = bound_recent_context(prepared.planning_context)
    early, metadata = early_conversation_decision(request, context, prepared.cutoff, work.catalog)
    if early is not None or metadata is not None:
        return {}, None, {"decision": "existing_scope_resolution", "model_called": False}
    model = TracedModel(legacy.model, work.trace)
    try:
        resolved, event = plan_conversation_request(
            request, context, work.catalog, legacy.config.pipeline, model, ROOT / "data/cache/plans",
            focus=legacy.config.conversation_focus, group_scope=legacy.config.group_scope_planning,
            skill=SupervisorSkill,
        )
    except PlanRejected:
        return {}, None, {"decision": "proposal_rejected_use_existing_planner", "model_called": True}
    if event.get("comparison_definition") or event.get("source") == "segment_margin_followup":
        return {}, None, {"decision": "use_existing_state_commit_path", "model_called": not event.get("cached", False)}
    update: State = {"supervisor_resolution": resolved}
    recovered = fill_verified_assignment(
        resolved, request, verified_assignment, work.catalog, legacy.config.pipeline,
    )
    if recovered:
        resolved = resolved.model_copy(update={"data": recovered})
    delegation = validate_delegation(resolved, request, context, work.catalog)
    if delegation and isinstance(delegation.task, InventoryDaysCall) and not legacy.config.verified_inventory_days:
        delegation = None
    if delegation:
        if delegation.research:
            try:
                validate_conversation_plan(
                    resolved.model_copy(update={"research": delegation.research.plan}),
                    request, context, work.catalog, legacy.config.pipeline,
                )
            except PlanRejected:
                delegation = None
        if delegation:
            update["delegation"] = delegation
    return update, delegation, {
        "decision": ("accepted_verified_tool_fallback" if recovered else "accepted_data_assignment")
        if delegation else "accepted_research_plan",
        "model_called": not event.get("cached", False) and event.get("model_called", True),
        "cache_hit": event.get("cached", False),
        "prompt_version": event.get("prompt_version"),
        "repairs": event.get("repairs", 0),
        "proposed_need_ids": [need.id for need in resolved.research.needs],
        "history_source_turn_ids": resolved.intent.history_source_turn_ids,
        "data_need_ids": list(delegation.need_ids) if delegation else [],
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
        if dispatch is None and (inventory_candidate or FACT_YEAR.search(question)):
            try:
                work.control.before_sql()
                work.catalog = work.executor.legacy.store.catalog()
                request = scheduled_request(work, cutoff)
                if inventory_candidate:
                    inventory = bind_inventory_days(request, prepared.planning_context, work.catalog)
                if not inventory and FACT_YEAR.search(question):
                    if re.search(SCOPE, question, re.IGNORECASE) or OLD_BASIS.search(question):
                        dispatch = choose_dispatch(prepared, work.turn, work.catalog, work.executor.read_older)
                    if dispatch is None:
                        source = "resolved_annual_scope"
                        dispatch = choose_dispatch(prepared, work.turn, work.catalog, natural=True)
            except Error as exc:
                span["dependency_error"] = type(exc).__name__
        plan = (
            SupervisorPlan(
                source="resolved_annual_scope" if inventory.history_source_turn_id else "explicit",
                as_of=cutoff, inventory=inventory, reason="verified_inventory_days_scope",
                history_source_turn_ids=(inventory.history_source_turn_id,) if inventory.history_source_turn_id else (),
            )
            if inventory else SupervisorPlan.from_dispatch(dispatch, source, cutoff)
        )
        fast_dispatch = dispatch if dispatch and (source != "resolved_annual_scope" or dispatch.usd_billions) else None
        if use_supervisor_model(work, fast_dispatch, inventory):
            try:
                if work.catalog is None:
                    work.control.before_sql()
                    work.catalog = work.executor.legacy.store.catalog()
                update, delegation, planning = propose_tasks(work, scheduled_request(work, cutoff), dispatch)
                span["planning"] = planning
                if delegation:
                    scoped = update["supervisor_resolution"]
                    plan = SupervisorPlan(
                        source="supervisor_model", as_of=cutoff,
                        financial=delegation.task if isinstance(delegation.task, ToolCall) else None,
                        inventory=delegation.task if isinstance(delegation.task, InventoryDaysCall) else None,
                        explanation=" ".join(n.source_quote for n in delegation.research.plan.needs)
                        if delegation.research else None,
                        reason="validated_model_assignment", history_source_turn_ids=tuple(scoped.intent.history_source_turn_ids),
                        report_document_ids=delegation.report_ids, usd_billions=delegation.usd_billions,
                    )
                elif "supervisor_resolution" in update:
                    plan = SupervisorPlan(source="supervisor_model", as_of=cutoff, reason="validated_model_research_plan")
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
        and len(dispatch.task.targets) == 1 and dispatch.task.targets[0].year > 1900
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
    }) as span:
        receipt = Receipt(values=[], missing=[], error_code="financial_index_unavailable")
        try:
            read_task = comparison_read(dispatch.task) if compare_previous else dispatch.task
            facts = (reader or work.executor.read)(read_task, cutoff, list(dispatch.report_ids))
            receipt = execute_tool(
                dispatch.task, facts, cutoff, dispatch.report_ids, compare_previous=compare_previous,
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
                result = work.executor.legacy(prepared, work.turn, work.trace, work.control)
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


def join(work, dispatch, receipt, research, explanation=None, *, proof=None, fallback=False, independent=False,
         model_review=False):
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
        if fallback and research and research.outcome in {Outcome.ANSWERED, Outcome.PARTIAL}:
            span["outputs"] = {
                "financial_amount": "research_fallback", "outcome": research.outcome,
                "filing_explanation": research.outcome if dispatch.research else None,
            }
            span["state_after"] = {"result": span["outputs"]}
            return research
        data_text = render_receipt(receipt, usd_billions=dispatch.usd_billions)
        covered = ("failed" if receipt.error_code else "complete" if not receipt.missing
                   else "partial" if receipt.values else "missing")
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
            accepted, gaps, statements, explanation_audit = review_explanation(
                explanation, draft, evidence, amount_comparison_verified=receipt.previous is not None,
            )
            room_for_review = (
                work.control.model_calls < work.control.policy.max_model_calls
                and work.control.provider_calls < work.control.policy.max_provider_calls
            )
            if model_review and room_for_review and gaps and accepted and not research_timeout:
                candidates = [key for key in gaps if key in accepted and key not in explanation_audit["citation_scope_conflicts"]]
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
            sections = [f"**{labels[need]} · 财报解释**\n\n{answer}" for need, answer in accepted.items()]
            if gaps:
                gap_reason = "当前证据不足以完整说明：" if independent else "当前证据不足以完整说明以下公司的管理层解释："
                if research_timeout:
                    gap_reason = "财报研究超时，未能交付："
                if research and research.error_code and not research_timeout:
                    gap_reason = "财报研究未完成，未能交付："
                sections.append(gap_reason + "、".join(labels[n] for n in gaps) + "。")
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
            full = covered == "complete" and research_ok and not comparison_missing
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
                fact_years=sorted({t.year for t in dispatch.task.targets}),
                metric=dispatch.task.metric or dispatch.task.operation, business_scope="consolidated",
                formula=dispatch.task.operation if dispatch.task.operation != "lookup" else None,
                unit=display_unit(receipt, dispatch.usd_billions),
                history_source_turn_ids=list(dispatch.history),
            )
            extra = research_text or ("财报解释未能交付。" if dispatch.research else "")
            result = (research or TurnResult(outcome=outcome)).model_copy(update={
                "answer": "\n\n".join(part for part in (data_text, extra) if part),
                "outcome": outcome, "resolved_question": work.prepared.request.question,
                "resolved_intent": fiscal_scope, "route": "financial_tools",
                "prompt_id": "decimal-v1", "pending_action": "clear",
                "presentation": presentation,
                "source_turn_ids": list(dict.fromkeys([*dispatch.history, *(research.source_turn_ids if research else [])])),
                "error_code": receipt.error_code or (research.error_code if research else None),
                "report_document_ids": sorted(
                    research_docs | {f.document_id for row in receipt.values for f in row.operands}
                ),
            })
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
        if compare_previous:
            span["outputs"]["annual_amount_comparison"] = "unverified" if comparison_missing else "source_verified"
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
            chosen = select_tool(delegation, TracedModel(work.executor.legacy.model, work.trace))
            span["outputs"] = {"selected_tool": chosen.model_dump(mode="json") if chosen else None}
            span["state_before"] = {"selected_tool": None}
            span["state_after"] = span["outputs"]
        if chosen is None:
            return {"receipt": Receipt(values=[], missing=["data_tool_selection_unresolved"])}
        assignment = replace(assignment, task=chosen)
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
    assignment = state.get("selected_dispatch") or plan.assignment()
    valid = valid_receipt(
        assignment.task, receipt, plan.as_of, assignment.report_ids,
        compare_previous=comparison_requested(work, assignment),
    )
    if not valid:
        receipt = Receipt(values=[], missing=[], error_code="invalid_financial_receipt")
    fallback = (
        plan.source in {"resolved_annual_scope", "supervisor_model"} and not receipt.values and not receipt.error_code
        and bool(receipt.missing) and all(
            note == "data_tool_selection_unresolved" or note.endswith("no_eligible_fact") for note in receipt.missing
        )
    )
    explanation = state.get("independent")
    if explanation and (state["schedule"] == "parallel" or not fallback):
        amounts = delivered_amounts(assignment.task, receipt, complete=False) or {}
        explanation = bind_explanation_amounts(explanation, amounts)
        # Both branches already ran on the parallel path. The filing result can stand alone.
        fallback = False
    elif delegation := state.get("delegation"):
        if delegation.research and valid and not fallback:
            explanation = bind_explanation_amounts(
                delegation.research, delivered_amounts(assignment.task, receipt, complete=False) or {},
            )
    elif assignment.research and work.catalog is not None and valid:
        explanation = prepare_explanation(
            scheduled_request(work, plan.as_of), work.catalog, work.executor.legacy.config.pipeline, assignment.task,
            receipt, assignment.research, assignment.report_ids,
        )
    if fallback:
        explanation = None
    with work.trace.stage("financial_review_data", {
        "task": assignment.task.model_dump(mode="json"), "value_count": len(state["receipt"].values),
        "cutoff": str(plan.as_of), "report_document_ids": list(assignment.report_ids),
        "previous_year": state["receipt"].previous.fact_fy if state["receipt"].previous else None,
    }) as span:
        span["state_before"] = {"verified_receipt": None, "explanation": None}
        span["outputs"] = {
            "receipt_valid": valid, "research_fallback": fallback,
            "handoff": explanation.trace() if explanation else None,
        }
        span["state_after"] = {
            "verified_receipt": {"value_count": len(receipt.values), "error_code": receipt.error_code},
            "explanation": span["outputs"]["handoff"], "research_fallback": fallback,
        }
    return {"verified_receipt": receipt, "explanation": explanation, "research_fallback": fallback}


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
    reason = ("no_verified_fact" if state.get("research_fallback") else "requested_filing_explanation"
              if state["plan"].explanation else "existing_scope_and_research")
    prepared = work.prepared
    explanation = None if state.get("research_fallback") else state.get("explanation") or state.get("independent")
    resolved = state.get("supervisor_resolution")
    if resolved:
        if explanation:
            resolved = resolved.model_copy(update={"research": explanation.plan})
        prepared = replace(prepared, supervisor_resolution=resolved, explanation_only=bool(explanation))
    elif explanation:
        prepared = replace(prepared, plan=explanation.plan, planning_context=None, explanation_only=True)
    result = run_research(work, prepared, reason, independent=state.get("independent") is not None)
    update: State = {"research": result}
    if prepared.explanation_only:
        update["research_proof"] = ResearchProof(
            work.trace.data.get("generation", {}),
            work.trace.data.get("runtime_evidence", []),
        )
    return update


def join_node(state: State, runtime: Runtime[Work]):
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
    return {"result": join(
        runtime.context, state.get("selected_dispatch") or state["plan"].assignment(),
        state.get("verified_receipt"), state.get("research"),
        state.get("explanation"), proof=state.get("research_proof"), fallback=state.get("research_fallback", False),
        independent=state.get("independent") is not None,
        model_review=state["plan"].source == "supervisor_model",
    )}


def after_data(state: State):
    if state["schedule"] == "parallel":
        return "join"
    return "research" if state["route"] == "data_then_research" or state["research_fallback"] else "join"


def dispatch_workers(state: State):
    if state["schedule"] == "parallel":
        return ["parallel_data", "parallel_research"]
    return "research" if state["route"] == "research" else "data"


@lru_cache(maxsize=1)
def compile_supervisor():
    graph = StateGraph(State, context_schema=Work)
    graph.add_node("plan", plan_node)
    graph.add_node("dispatch", dispatch_node)
    graph.add_node("data", data_node)
    graph.add_node("parallel_data", parallel_data_node)
    graph.add_node("parallel_research", research_node)
    graph.add_node("review_data", review_data_node)
    graph.add_node("research", research_node)
    graph.add_node("join", join_node)
    graph.add_edge(START, "plan")
    graph.add_edge("plan", "dispatch")
    graph.add_conditional_edges("dispatch", dispatch_workers, ["research", "data", "parallel_data", "parallel_research"])
    graph.add_edge("data", "review_data")
    graph.add_edge(["parallel_data", "parallel_research"], "review_data")
    graph.add_conditional_edges("review_data", after_data, ["research", "join"])
    graph.add_edge("research", "join")
    graph.add_edge("join", END)
    return graph.compile(name="financial_supervisor")


class FinancialTurnExecutor:
    def __init__(self, legacy, *, supervised=False, read_older=None, parallel_reader=None):
        self.legacy, self.supervised, self.read_older = legacy, supervised, read_older
        self.parallel_reader = parallel_reader

    def read(self, task, cutoff, report_ids):
        return read_facts(self.legacy.store, task, cutoff, report_ids)

    def __call__(self, prepared, turn, trace, control):
        work = Work(self, prepared, turn, trace, control)
        if self.supervised:
            return compile_supervisor().invoke({}, context=work)["result"]
        decision = legacy_assignment(work)
        receipt = run_data(work, decision) if decision else None
        research = run_research(work, prepared, "requested_filing_explanation" if decision else None) if (
            decision is None or decision.research
        ) else None
        return join(work, decision, receipt, research)
