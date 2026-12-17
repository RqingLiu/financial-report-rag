"""Durable conversation coordinator with explicitly injected execution ports."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langsmith import tracing_context
from pydantic import Field

from finrag.agent.cash_flow_followup import PARTIAL_VERSION as CASH_FLOW_PARTIAL_VERSION
from finrag.agent.cash_flow_followup import cash_flow_followup, flow_request
from finrag.agent.comparison_reuse import (
    baseline_request,
    comparable_answer,
    comparison_request,
    temporary_group_request,
)
from finrag.agent.consolidated_followup import statement_followup, statement_request
from finrag.agent.conversation_baselines import references_pending_option
from finrag.agent.conversation_cutoff import CutoffDecision, resolve_cutoff
from finrag.agent.conversation_layers import HistoryDecision, apply_baseline_mutation, registry_for
from finrag.agent.conversation_planning import (
    ConversationPlan,
    ConversationPlanningContext,
    build_planning_context,
    observed_report_ids,
)
from finrag.agent.customer_disclosure import customer_end_use, customer_use_request
from finrag.agent.filing_period import period_end_answer, period_question
from finrag.agent.inventory_followup import (
    bridge_question,
    inventory_bridge_followup,
    inventory_quarter_boundary,
    quarter_question,
)
from finrag.agent.market_share import market_share_boundary, proposed_denominator
from finrag.agent.pinned_business_table import pinned_table_question, reuse_pinned_business_table
from finrag.agent.planner import Contract, Plan, PlanRejected, Request
from finrag.agent.policy import RunControl, RunPolicy, bind_control, terminal_failure
from finrag.agent.presentation import (
    TableRequest,
    capture_presentation,
    format_request,
    rehydrate,
    transform,
)
from finrag.agent.published_segment import follow_segment, segment_question
from finrag.agent.segment_attribution import attribution_question, follow_attribution
from finrag.agent.segment_followup import YOY_MARGIN, prior_operating_margin
from finrag.agent.state import (
    BaselineRegistry,
    ComparisonSources,
    Conversation,
    ConversationTurn,
    Outcome,
    PendingClarification,
    PresentationSnapshot,
    ResolvedIntent,
    SavedComparison,
    TurnInput,
    TurnResult,
    apply_comparison_patch,
)
from finrag.answering.statement_lookup import (
    lookup_consolidated_line,
    lookup_year,
    render_consolidated_line,
    requested_consolidated_line,
)
from finrag.core.tracing import Trace


class MemoryView(Contract):
    policy_id: str
    version: str
    source_turn_ids: list[str] = Field(default_factory=list)
    text: str = Field(default="", max_length=24000)
    error_code: str | None = None


class Resolution(Contract):
    policy_id: str
    version: str
    resolved_question: str = Field(min_length=1, max_length=16000)
    source_turn_ids: list[str] = Field(default_factory=list)
    reason: str = Field(max_length=1000)
    error_code: str | None = None


class RetrievalDecision(Contract):
    policy_id: str
    version: str
    route: Literal[
        "transform", "reuse_evidence", "retrieve_missing", "retrieve_full", "clarify", "unsupported"
    ]
    reason: str = Field(max_length=1000)
    search_queries: list[str] = Field(default_factory=list, max_length=192)
    error_code: str | None = None


@dataclass(frozen=True)
class PreparedTurn:
    request: Request
    memory: MemoryView
    resolution: Resolution
    decision: RetrievalDecision
    plan: Plan | None = None  # Trusted adapter input, never a client HTTP field.
    planning_context: ConversationPlanningContext | None = None
    table_request: TableRequest | None = None
    presentation_prior: ConversationTurn | None = None
    comparison_reuse: bool = False
    period_lookup: bool = False
    customer_disclosure: bool = False
    cash_flow_basis: bool = False
    history_decision: HistoryDecision | None = None
    cutoff: CutoffDecision | None = None
    recent_turns: tuple[ConversationTurn, ...] = ()
    peer_turn_id: str | None = None
    saved_comparison: SavedComparison | None = None
    archived_refs: tuple[ConversationTurn, ...] = ()
    baseline_registry: BaselineRegistry | None = None
    explanation_only: bool = False
    supervisor_resolution: ConversationPlan | None = None
    comparison_sources: ComparisonSources | None = None
    reuse_checked: bool = False


@dataclass(frozen=True)
class EvidenceReceipt:
    """Turn-local handoff at the evidence gate. Contains neither a draft nor a live client."""

    prepared: PreparedTurn
    plan: Plan
    passages: tuple[dict, ...]
    status: TurnResult

    def summary(self):
        return {
            "availability": "unverified",
            "need_ids": [need.id for need in self.plan.needs],
            "citations": [row["citation"] for row in self.passages],
            "documents": sorted({row["document_id"] for row in self.passages}),
        }


def prepare_research_turn(
    conversation, turn, history, *, eligible_results=(), presentation_reuse=False,
    layered_baselines=False,
):
    """Opt-in preparation for callers injecting the existing research executor."""
    history = [item.context_view() for item in history if item.eligible_for_context]
    context = build_planning_context(conversation, turn, history, eligible_results=eligible_results)
    scope = turn.input.scope_patch.apply(conversation.scope)
    raw = turn.input.raw_message
    patch = turn.input.scope_patch
    previous = next((
        old for old in history
        if old.conversation_id == conversation.id and old.sequence == turn.sequence - 1
        and old.can_update_context and old.result and old.result.disclosure_as_of
    ), None)
    cutoff = resolve_cutoff(
        raw, scope.as_of or conversation.default_as_of, locked=context.cutoff_locked,
        previous_turn=(previous.result.disclosure_as_of, previous.id) if previous else None,
    )
    registry = registry_for(conversation) if layered_baselines else None
    if (
        registry is not None and cutoff.reason == "conversation_default"
        and (pending := context.pending_clarification) and pending.baseline_options
        and "as_of" not in patch.set.model_fields_set and "as_of" not in patch.clear
        and references_pending_option(raw, pending, registry)
    ):
        origin = next((item for item in history if item.id == pending.originating_turn_id
                       and item.conversation_id == conversation.id and item.status == "completed"), None)
        if origin and origin.result and origin.result.disclosure_as_of:
            cutoff = CutoffDecision(
                cutoff.original, origin.result.disclosure_as_of, "baseline_clarification_cutoff",
                source_turn_id=origin.id,
            )
    reuse = (
        presentation_reuse and turn.input.interaction != "topic_switch" and not turn.input.clarification_id
        and not patch.set.model_fields_set and not patch.clear and not turn.input.comparison_patch
        and conversation.pending is None
    )
    table = format_request(raw) if reuse else None
    finance = reuse and (YOY_MARGIN.fullmatch(raw.strip()) or requested_consolidated_line(raw))
    baseline = bool(reuse and baseline_request(raw))
    temporary_group = bool(reuse and temporary_group_request(raw))
    period = bool(reuse and period_question(raw))
    market_share = bool(reuse and proposed_denominator(raw))
    pinned_table = bool(reuse and pinned_table_question(raw))
    statement = bool(reuse and statement_request(raw))
    segment = bool(reuse and (segment_question(raw) or attribution_question(raw)))
    quarter = bool(reuse and quarter_question(raw))
    cash_flow = bool(reuse and flow_request(raw))
    prior = next((
        old for old in history
        if old.sequence == turn.sequence - 1 and old.conversation_id == turn.conversation_id
        and old.status == "completed" and old.result
        and (
            old.result.outcome == "answered"
            or (cash_flow and old.result.outcome == "partial_answer"
                and old.result.prompt_id == CASH_FLOW_PARTIAL_VERSION)
        )
        and not old.result.error_code and old.result.presentation is not None
    ), None) if any((table, finance, baseline, temporary_group, period, market_share,
                    pinned_table, statement, segment, quarter, cash_flow)) else None
    return PreparedTurn(
        request=Request(
            question=raw,
            as_of=scope.as_of or conversation.default_as_of,
            confirmed_context=scope.model_dump(mode="json", exclude_unset=True),
        ),
        memory=MemoryView(
            policy_id="scoped-user-history",
            version="1",
            source_turn_ids=[previous.turn_id for previous in context.recent_users],
        ),
        resolution=Resolution(
            policy_id="same-call-planning",
            version="1",
            resolved_question=raw,
            reason="Resolve intent inside the research planner.",
        ),
        decision=RetrievalDecision(
            policy_id="research-plan",
            version="1",
            route="transform" if table else "retrieve_full",
            reason="Reformat the immediately prior cited result." if table
            else "The inner plan decides whether to retrieve or clarify.",
        ),
        planning_context=context,
        table_request=table,
        presentation_prior=prior,
        comparison_reuse=baseline or bool(reuse and comparison_request(raw)),
        period_lookup=period,
        customer_disclosure=bool(reuse and customer_use_request(raw)),
        cash_flow_basis=cash_flow,
        cutoff=cutoff,
        recent_turns=tuple(history),
        peer_turn_id=conversation.peer_turn_id if not (patch.clear or patch.set.model_fields_set) else None,
        saved_comparison=None if turn.input.comparison_patch else conversation.comparison_baseline,
        baseline_registry=registry,
    )


class TurnExecutor(Protocol):
    def __call__(
        self, prepared: PreparedTurn, turn: ConversationTurn, trace: Trace, control: RunControl
    ) -> TurnResult: ...


class CompactState(TypedDict):
    conversation_id: str
    turn_id: str
    revision: int
    phase: str


@dataclass
class ConversationContext:
    conversation: Conversation
    turn: ConversationTurn
    trace: Trace
    control: RunControl
    prepare: Callable
    execute: TurnExecutor
    prepared: PreparedTurn | None = None
    result: TurnResult | None = None


def build_conversation_graph(checkpointer):
    """Checkpoints hold identifiers/progress, not transcript, documents or clients."""

    def prepare(state, runtime: Runtime[ConversationContext]):
        ctx = runtime.context
        with ctx.trace.stage(
            "conversation_prepare",
            {
                "turn_id": ctx.turn.id,
                "state_before": ctx.conversation.model_dump(mode="json", exclude={"owner_id"}),
            },
        ) as stage:
            ctx.control.enter_node("conversation_prepare")
            ctx.prepared = ctx.prepare(ctx.conversation, ctx.turn)
            if not isinstance(ctx.prepared, PreparedTurn):
                raise TypeError("invalid_prepared_turn")
            if any(
                port.error_code
                for port in (ctx.prepared.memory, ctx.prepared.resolution, ctx.prepared.decision)
            ):
                raise ValueError("conversation_policy_port_failed")
            scope = ctx.turn.input.scope_patch.apply(ctx.conversation.scope)
            cutoff = scope.as_of or ctx.conversation.default_as_of
            # A resolver may change wording, never the typed explicit scope/cutoff.
            if (
                ctx.prepared.request.as_of != cutoff
                or ctx.prepared.request.confirmed_context
                != scope.model_dump(mode="json", exclude_unset=True)
                or ctx.prepared.request.question != ctx.prepared.resolution.resolved_question
            ):
                raise ValueError("prepared_scope_mismatch")
            comparison = apply_comparison_patch(
                ctx.conversation.comparison_baseline,
                ctx.turn.input.comparison_patch,
                ctx.turn.id,
                topic_switch=ctx.turn.input.interaction == "topic_switch",
            )
            ctx.control.check()
            stage["outputs"] = {
                "comparison_baseline": comparison.model_dump(mode="json") if comparison else None,
                "scope": scope.model_dump(mode="json"),
                "as_of": str(cutoff),
                "raw_question": ctx.turn.input.raw_message,
                "resolved_question": ctx.prepared.resolution.resolved_question,
                "route": ctx.prepared.decision.model_dump(mode="json"),
                "memory": ctx.prepared.memory.model_dump(mode="json"),
                "scope_basis": "explicit_patch_then_confirmed_conversation",
                "scope_source_turns": ctx.conversation.scope_sources,
                "planning_context": (
                    ctx.prepared.planning_context.model_dump(mode="json")
                    if ctx.prepared.planning_context
                    else None
                ),
            }
            if ctx.prepared.history_decision is not None:
                stage["outputs"]["history_decision"] = ctx.prepared.history_decision.model_dump(mode="json")
            if ctx.prepared.cutoff and ctx.prepared.cutoff.reason != "conversation_default":
                stage["outputs"]["disclosure_cutoff"] = ctx.prepared.cutoff.trace()
        return {"phase": "prepared"}

    def execute(state, runtime: Runtime[ConversationContext]):
        ctx = runtime.context
        with ctx.trace.stage("conversation_execute", {"turn_id": ctx.turn.id}) as stage:
            ctx.control.enter_node("conversation_execute")
            ctx.result = TurnResult.model_validate(
                ctx.execute(ctx.prepared, ctx.turn, ctx.trace, ctx.control)
            )
            if ctx.result.baseline_mutation is not None:
                try:
                    apply_baseline_mutation(ctx.conversation, ctx.turn, ctx.result)
                except ValueError as exc:
                    raise PlanRejected(str(exc)) from exc
            ctx.control.check()
            stage["outputs"] = {
                "outcome": str(ctx.result.outcome),
                "evidence": len(ctx.result.evidence),
                "pending": bool(ctx.result.pending),
            }
        return {"phase": "executed"}

    graph = StateGraph(CompactState, context_schema=ConversationContext)
    graph.add_node("prepare", prepare)
    graph.add_node("execute_turn", execute)
    graph.add_edge(START, "prepare")
    graph.add_edge("prepare", "execute_turn")
    graph.add_edge("execute_turn", END)
    return graph.compile(checkpointer=checkpointer, name="finrag_conversation_foundation")


class ConversationCoordinator:
    """Feature and provider calls are separately off by default.

    Never resume a checkpoint via invoke(None): durable admission owns replay protection.
    Application records are authoritative if checkpoint writes or a worker fail.
    """

    def __init__(
        self,
        repository,
        prepare,
        execute,
        *,
        enabled=False,
        policy=None,
        trace_sink=None,
        live=False,
        sql_limit=None,
    ):
        self.repository, self.prepare, self.execute = repository, prepare, execute
        self.enabled = enabled
        self.trace_sink = trace_sink
        self.policy = policy or RunPolicy()
        self.live = live
        self.sql_limit = sql_limit

    def submit(
        self,
        conversation_id,
        owner_id,
        message: TurnInput,
        *,
        cancelled=None,
        clock=None,
        on_event=None,
        admitted=None,
    ):
        if not self.enabled:
            raise ValueError("conversation_feature_disabled")
        turn, token = (
            admitted
            if admitted is not None
            else self.repository.admit(conversation_id, owner_id, message)
        )
        if token is None:
            return turn  # Includes running/interrupted receipts; never re-execute.
        c = self.repository.get(conversation_id, owner_id)
        trace = Trace(
            turn.id,
            {
                "conversation_id": c.id,
                "turn_id": turn.id,
                "raw_message": message.raw_message,
                "scope_patch": message.scope_patch.model_dump(mode="json"),
            },
            on_event,
            # The server admits one execution per turn. This ID survives loss of the trace file.
            run_id=turn.id,
        )
        mode = "live_conversation" if self.live else "offline_contract_fixture"
        trace.data["observation_mode"] = mode
        kwargs = {"clock": clock} if clock is not None else {}
        control = RunControl(
            trace.data["run_id"],
            self.policy,
            cancelled=cancelled or (lambda: False),
            provider_calls_enabled=self.live,
            sql_limit=self.sql_limit,
            answer_expected=True,
            **kwargs,
        )
        ctx = ConversationContext(c, turn, trace, control, self.prepare, self.execute)
        result = None
        with bind_control(control), tracing_context(enabled=False):
            try:
                with self.repository.checkpointer() as saver:
                    build_conversation_graph(saver).invoke(
                        {
                            "conversation_id": c.id,
                            "turn_id": turn.id,
                            "revision": c.revision,
                            "phase": "admitted",
                        },
                        {
                            "configurable": {"thread_id": c.id},
                            "recursion_limit": control.policy.max_nodes + 2,
                        },
                        context=ctx,
                    )
                control.check()
                result = ctx.result
                if result is None:
                    raise ValueError("missing_turn_result")
            except Exception as exc:  # noqa: BLE001 — sanitized boundary; never retry.
                from finrag.agent.graph import error_outcome

                exc = terminal_failure(exc, control)
                result = TurnResult(
                    outcome=str(error_outcome(exc)),
                    error_code=getattr(exc, "code", type(exc).__name__),
                    billing_unknown=bool(ctx.result and ctx.result.billing_unknown),
                )
            finally:
                from finrag.agent.runner import release_unused

                cleanup = release_unused(trace, control, {"outcome": result.outcome if result else "interrupted"})
                if result is not None and trace.data.get("cleanup_error"):
                    result = TurnResult(
                        outcome=cleanup["outcome"],
                        error_code=trace.data["cleanup_error"]["code"],
                        billing_unknown=True,
                    )
        if ctx.prepared:
            if ctx.prepared.planning_context is None:
                result.resolved_question = ctx.prepared.resolution.resolved_question
                result.route = ctx.prepared.decision.route
                result.reason = ctx.prepared.decision.reason
            elif result.resolved_intent is None:
                result.resolved_question = ctx.prepared.request.question
            result.policy_versions = {
                name: f"{port.policy_id}:{port.version}"
                for name, port in [
                    ("memory", ctx.prepared.memory),
                    ("resolution", ctx.prepared.resolution),
                    ("retrieval", ctx.prepared.decision),
                ]
            }
            anchor = (
                result.resolved_intent.comparison_source_turn_id if result.resolved_intent else None
            )
            cutoff = ctx.prepared.cutoff
            if cutoff and not cutoff.needs_clarification and not result.error_code:
                result.disclosure_as_of = cutoff.effective
            result.source_turn_ids = list(
                dict.fromkeys(
                    [
                        *result.source_turn_ids,
                        *ctx.prepared.memory.source_turn_ids,
                        *ctx.prepared.resolution.source_turn_ids,
                        *([anchor] if anchor else []),
                        *([cutoff.source_turn_id] if cutoff and cutoff.source_turn_id else []),
                    ]
                )
            )
        # Only the final ledger state can distinguish unused answer capacity from
        # an unsettled provider request. Preserve explicit upstream uncertainty.
        result.billing_unknown = result.billing_unknown or bool(control.held)
        result.usage = control.snapshot()
        result.observation_mode = mode
        result.duration_seconds = max(0, control.clock() - control.started)
        # Exactly one terminal application commit. DB failure leaves an active receipt.
        with trace.stage("conversation_commit", {"turn_id": turn.id}) as stage:
            completed, saved = self.repository.complete_with_state(c.id, owner_id, turn.id, token, result)
            stage["outputs"] = {
                "state_after": saved.model_dump(mode="json", exclude={"owner_id"}),
                "status": completed.status,
                "revision": completed.sequence,
            }
        trace.data["status"] = completed.status
        trace.data["usage"] = result.usage
        if self.trace_sink:
            try:
                self.trace_sink(turn.id, trace.data)
            except Exception:  # noqa: BLE001, S110 — trace storage cannot rerun committed execution.
                pass
        return completed


class ExistingTurnExecutor:
    """Bridge to the TurnGraph using trusted context or a prevalidated receipt.

    Resources are injected; this adapter never constructs model clients or owns a ledger.
    PaidClient follows the coordinator's explicit provider policy and shared limits.
    """

    def __init__(self, config, store, model, embedder, ce=None, *, history_recovery=None,
                 baseline_selection=None):
        self.history_recovery = history_recovery
        self.baseline_selection = baseline_selection
        self.config, self.store, self.model, self.embedder, self.ce = (
            config,
            store,
            model,
            embedder,
            ce,
        )

    def _reuse_financial_evidence(self, prepared, trace, control):
        from psycopg import Error

        from finrag.answering.segment_margin import verified_segment_margin

        prior, ctx, request = prepared.presentation_prior, prepared.planning_context, prepared.request
        snapshot = prior.result.presentation if prior and prior.result else None
        if ctx is None or snapshot is None or prior.id != ctx.latest_focus_turn_id:
            return None
        lookup = requested_consolidated_line(request.question)
        if not lookup and (not self.config.segment_routing or not YOY_MARGIN.fullmatch(request.question.strip())):
            return None
        stage_name = "consolidated_statement_reuse" if lookup else "segment_margin_reuse"
        with trace.stage(stage_name, {
            "source_turn_id": prior.id, "question": request.question, "as_of": str(request.as_of),
        }) as stage:
            try:
                catalog = self.store.catalog()
                if lookup:
                    if not (year := lookup_year(request, ctx)):
                        stage["outputs"] = {"decision": "scope_not_bound"}
                        return None
                    metric, labels = lookup
                    intent = ResolvedIntent(
                        question=request.question, tickers=ctx.latest_focus.tickers, fact_years=[year],
                        metric=metric, business_scope=ctx.latest_focus.business_scope,
                        history_source_turn_ids=[prior.id],
                    )
                evidence = rehydrate(snapshot, request, self.store) or {}
                evidence = {key: e for key, e in evidence.items() if e["document_id"] in ctx.prior_report_ids}
                if not lookup:
                    if not (binding := prior_operating_margin(
                        request, ctx, catalog, snapshot.statements, evidence=evidence,
                    )):
                        stage["outputs"] = {"decision": "scope_not_bound"}
                        return None
                    name, intent = binding
                resolution = {"intent": intent.model_dump(mode="json"), "retained_result_ids": []}
                if lookup:
                    match = lookup_consolidated_line(
                        evidence, catalog, self.store.block_payloads, ticker=intent.tickers[0], year=year, labels=labels,
                    )
                    answer = render_consolidated_line(match, metric) if match else None
                else:
                    answer = verified_segment_margin({
                        "segment_margin_reference": name,
                        "plan": {"needs": [{"id": "n1"}], "as_of": str(request.as_of)},
                        "conversation_resolution": resolution,
                        "runtime_evidence": [{**e, "citation": key} for key, e in evidence.items()],
                    }, self.store.block_payloads)
                    if answer:
                        intent = intent.model_copy(update={"business_scope": name, "business_members": []})
                        resolution = {"intent": intent.model_dump(mode="json"), "retained_result_ids": []}
            except Error:
                stage["outputs"] = {"decision": "source_metadata_unavailable"}
                return None
            if not answer:
                stage["outputs"] = {"decision": "eligible_statement_unavailable"}
                return None
            control.enter_node("answer")
            trace.operation_id = control.operation_id
            citation, = answer["structured_answer"]["sections"][0]["citations"]
            doc = evidence[citation]["document_id"]
            trace.data.update(
                status="generated", conversation_resolution=resolution, generation=answer,
                runtime_evidence=[{**evidence[citation], "citation": citation}],
            )

            stage["outputs"] = {
                "decision": "reused", "document_id": doc, "citation": citation,
                "business_scope": intent.business_scope, "fact_years": intent.fact_years,
                **({"source_value": answer["source_value"]} if lookup
                   else {"calculations": answer["arithmetic_audit"]["results"]}),
            }
            return TurnResult(
                outcome="answered", answer=answer["answer"], route="reuse_evidence",
                reason="verified_prior_consolidated_line" if lookup else "verified_prior_segment_margin",
                resolved_question=request.question,
                resolved_intent=intent, source_turn_ids=[prior.id], report_document_ids=[doc],
                citation_map={citation: {"source_turn_id": prior.id, "previous_id": citation, "document_id": doc}},
                presentation=PresentationSnapshot(
                    as_of=request.as_of, statements=[answer["answer"]], citations={citation: snapshot.citations[citation]},
                ),
                pending_action="clear", prompt_id=answer["prompt_version"],
            )

    def _reuse_comparison(self, prepared, trace, control):
        from psycopg import Error

        with trace.stage("restated_comparison_reuse", {"question": prepared.request.question}) as stage:
            try:
                verified = comparable_answer(
                    prepared, self.store, temporary_reuse=self.config.verified_temporary_group_reuse,
                )
            except Error:
                stage["outputs"] = {"decision": "source_metadata_unavailable"}
                return None
            if not verified:
                stage["outputs"] = {"decision": "source_or_scope_unverified"}
                return None
            result, evidence, row = verified
            control.enter_node("answer")
            trace.operation_id = control.operation_id
            trace.data.update(
                status="generated", runtime_evidence=evidence,
                conversation_resolution={"intent": result.resolved_intent.model_dump(mode="json"), "retained_result_ids": []},
                generation={"answer": result.answer, "prompt_version": "verified-restated-comparison-v1",
                            "model_called": False, "structured_answer": {"sections": [{"need_id": "n1",
                            "status": "supported", "answer": result.answer, "citations": ["E1"], "missing_evidence": []}],
                            "limitations": []}},
            )
            if result.comparison_definition:
                trace.data["comparison_definition"] = result.comparison_definition.model_dump(mode="json")
            stage["outputs"] = {"decision": result.reason, "report_document_ids": result.report_document_ids,
                                "source_turn_ids": result.source_turn_ids, "verified_row": row}
            return result

    def _answer_period_end(self, prepared, trace, control):
        from psycopg import Error

        with trace.stage("filing_period_metadata", {"question": prepared.request.question,
                                                    "as_of": str(prepared.request.as_of)}) as stage:
            try:
                verified = period_end_answer(prepared, self.store)
            except Error:
                stage["outputs"] = {"decision": "catalog_unavailable"}
                return None
            if not verified:
                stage["outputs"] = {"decision": "period_scope_unresolved"}
                return None
            result, metadata, evidence = verified
            control.enter_node("answer")
            trace.operation_id = control.operation_id
            trace.data.update(
                status="metadata_answer", runtime_evidence=evidence, metadata_response=metadata,
                conversation_resolution={"intent": result.resolved_intent.model_dump(mode="json"), "retained_result_ids": []},
            )
            stage["outputs"] = {"decision": result.reason, **metadata, "reused_evidence": bool(evidence)}
            return result

    def _answer_market_share(self, prepared, trace, control):
        from psycopg import Error

        with trace.stage("market_share_boundary", {"question": prepared.request.question}) as stage:
            try:
                verified = market_share_boundary(prepared, self.store)
            except Error:
                stage["outputs"] = {"decision": "source_blocks_unavailable"}
                return None
            if not verified:
                stage["outputs"] = {"decision": "prior_comparison_unverified"}
                return None
            result, evidence = verified
            control.enter_node("answer")
            trace.operation_id = control.operation_id
            metadata = {
                "answer": result.answer, "source": result.reason, "model_called": False,
                "report_document_ids": result.report_document_ids,
            }
            trace.data.update(
                status="insufficient_evidence", runtime_evidence=evidence, metadata_response=metadata,
                conversation_resolution={
                    "intent": result.resolved_intent.model_dump(mode="json"), "retained_result_ids": [],
                },
            )
            stage["outputs"] = {**metadata, "source_turn_ids": result.source_turn_ids,
                                "citations": result.citation_map}
            return result

    def _reuse_pinned_business_table(self, prepared, trace, control):
        from psycopg import Error

        with trace.stage("pinned_business_table", {"question": prepared.request.question}) as stage:
            try:
                verified = reuse_pinned_business_table(prepared, self.store)
            except Error:
                stage["outputs"] = {"decision": "source_blocks_unavailable"}
                return None
            if not verified:
                stage["outputs"] = {"decision": "cited_annual_row_unverified"}
                return None
            result, evidence, generation = verified
            control.enter_node("answer")
            trace.operation_id = control.operation_id
            trace.data.update(
                status="generated", runtime_evidence=[evidence], generation=generation,
                conversation_resolution={
                    "intent": result.resolved_intent.model_dump(mode="json"), "retained_result_ids": [],
                },
            )
            stage["outputs"] = {"decision": result.reason, "report_document_ids": result.report_document_ids,
                                "source_turn_ids": result.source_turn_ids, **generation}
            return result

    def _answer_consolidated_statement(self, prepared, trace, control):
        from psycopg import Error

        with trace.stage("consolidated_statement_followup", {"question": prepared.request.question}) as stage:
            try:
                verified = statement_followup(prepared, self.store)
            except Error:
                stage["outputs"] = {"decision": "source_blocks_unavailable"}
                return None
            if not verified:
                stage["outputs"] = {"decision": "consolidated_statement_unverified"}
                return None
            result, evidence, generation = verified
            control.enter_node("answer")
            trace.operation_id = control.operation_id
            trace.data.update(
                status="generated", runtime_evidence=[evidence], generation=generation,
                conversation_resolution={
                    "intent": result.resolved_intent.model_dump(mode="json"), "retained_result_ids": [],
                },
            )
            stage["outputs"] = {"decision": result.reason, "report_document_ids": result.report_document_ids,
                                "source_turn_ids": result.source_turn_ids, **generation}
            return result

    def _answer_source_bound(self, prepared, trace, control, name, resolve):
        from psycopg import Error

        with trace.stage(name, {"question": prepared.request.question}) as stage:
            try:
                verified = resolve(prepared, self.store)
            except Error:
                stage["outputs"] = {"decision": "source_blocks_unavailable"}
                return None
            if not verified:
                stage["outputs"] = {"decision": "source_unverified"}
                return None
            result, evidence, generation = verified
            control.enter_node("answer")
            trace.operation_id = control.operation_id
            trace.data.update(
                status="generated" if result.outcome == "answered" else str(result.outcome),
                runtime_evidence=evidence, generation=generation,
                conversation_resolution={
                    "intent": result.resolved_intent.model_dump(mode="json"), "retained_result_ids": [],
                },
            )
            stage["outputs"] = {"decision": result.reason, "report_document_ids": result.report_document_ids,
                                "source_turn_ids": result.source_turn_ids, **generation}
            return result

    def __call__(self, prepared, turn, trace, control):
        if prepared.plan is None and prepared.planning_context is None:
            raise ValueError("trusted_prepared_plan_required")
        self.record_inputs(prepared, trace)
        if (
            not prepared.explanation_only and not prepared.reuse_checked
            and (result := self.try_reuse(prepared, turn, trace, control))
        ):
            return result
        return self._execute_graph(prepared, turn, trace, control)

    def record_inputs(self, prepared, trace):
        trace.data["inputs"].update(
            original_question=prepared.request.question,
            reading_context=prepared.request.reading_context,
            confirmed_context=prepared.request.confirmed_context,
            as_of=str(prepared.request.as_of),
        )
        trace.data["config"] = self.config.model_dump(mode="json")
        if self.history_recovery:
            trace.data["conversation_memory_policy"] = self.history_recovery.mode

    def try_reuse(self, prepared, turn, trace, control):
        from finrag.agent.runner import finish

        cutoff = prepared.cutoff
        if self.baseline_selection and not (cutoff and cutoff.needs_clarification):
            request = prepared.request.model_copy(update={"as_of": cutoff.effective}) if cutoff else prepared.request
            if written := self.baseline_selection.write(request, turn, self.store, trace):
                result, evidence = written
                trace.data["inputs"]["as_of"] = str(request.as_of)
                if cutoff:
                    trace.data["conversation_cutoff"] = cutoff.trace()
                trace.data.update(status=str(result.outcome), runtime_evidence=evidence)
                if result.outcome == "clarification_required":
                    result = result.model_copy(update={
                        "pending": PendingClarification(
                            id=f"clarify-{turn.id}"[:64], originating_turn_id=turn.id,
                            scope_revision=turn.sequence, unresolved_fields=["comparison"],
                            question=result.answer,
                        ),
                        "pending_action": "replace",
                    })
                elif result.resolved_intent:
                    trace.data["conversation_resolution"] = {
                        "intent": result.resolved_intent.model_dump(mode="json"),
                        "retained_result_ids": [],
                    }
                finish(trace, control, {"outcome": result.outcome}, [])
                return result
        if cutoff and (cutoff.needs_clarification or cutoff.effective != cutoff.original):
            return None
        if (
            self.config.presentation_reuse and self.config.group_scope_planning
            and prepared.comparison_reuse
            and (result := self._reuse_comparison(prepared, trace, control))
        ):
            finish(trace, control, {"outcome": result.outcome}, [])
            return result

        if (
            (self.history_recovery and self.history_recovery.applies(prepared.request.question))
            or (self.baseline_selection and self.baseline_selection.applies(
                prepared.request, prepared.planning_context
            ))
        ):
            return None
        if self.config.presentation_reuse and prepared.table_request is not None:
            result = transform(
                prepared, prepared.presentation_prior, prepared.table_request,
                self.store, self.model, trace, control,
            )
            trace.data["status"] = "generated" if result.outcome == "answered" else str(result.outcome)
            trace.data["presentation_route"] = {
                "route": result.route, "reason": result.reason, "source_turn_ids": result.source_turn_ids,
            }
            if result.resolved_intent:
                trace.data["conversation_resolution"] = {
                    "intent": result.resolved_intent.model_dump(mode="json"),
                    "retained_result_ids": [],
                }
            if result.outcome == "answered":
                trace.data["generation"] = {"answer": result.answer, "prompt_version": "presentation-v1"}
            else:
                trace.data["metadata_response"] = {"answer": result.answer}
            finish(trace, control, {"outcome": result.outcome}, [])
            return result

        if (
            self.config.presentation_reuse and self.config.group_scope_planning
            and self.config.verified_temporary_group_reuse and prepared.presentation_prior is not None
            and temporary_group_request(prepared.request.question)
            and (result := self._reuse_comparison(prepared, trace, control))
        ):
            finish(trace, control, {"outcome": result.outcome}, [])
            return result

        if self.config.presentation_reuse and prepared.period_lookup and (result := self._answer_period_end(prepared, trace, control)):
            finish(trace, control, {"outcome": result.outcome}, [])
            return result

        if (
            self.config.presentation_reuse and self.config.verified_market_share_boundary
            and prepared.presentation_prior is not None and proposed_denominator(prepared.request.question)
            and (result := self._answer_market_share(prepared, trace, control))
        ):
            finish(trace, control, {"outcome": result.outcome}, [])
            return result

        if (
            self.config.presentation_reuse and self.config.verified_pinned_business_table
            and prepared.presentation_prior is not None and pinned_table_question(prepared.request.question)
            and (result := self._reuse_pinned_business_table(prepared, trace, control))
        ):
            finish(trace, control, {"outcome": result.outcome}, [])
            return result

        if (
            self.config.presentation_reuse and self.config.verified_consolidated_followup
            and prepared.presentation_prior is not None and statement_request(prepared.request.question)
            and (result := self._answer_consolidated_statement(prepared, trace, control))
        ):
            finish(trace, control, {"outcome": result.outcome}, [])
            return result

        if (
            self.config.presentation_reuse and self.config.segment_routing
            and self.config.verified_published_segment and segment_question(prepared.request.question)
            and (result := self._answer_source_bound(prepared, trace, control, "published_segment", follow_segment))
        ):
            finish(trace, control, {"outcome": result.outcome}, [])
            return result

        if (
            self.config.presentation_reuse and self.config.segment_routing
            and self.config.verified_segment_attribution and prepared.presentation_prior is not None
            and attribution_question(prepared.request.question)
            and (result := self._answer_source_bound(
                prepared, trace, control, "segment_margin_attribution", follow_attribution,
            ))
        ):
            finish(trace, control, {"outcome": result.outcome}, [])
            return result

        if (
            self.config.verified_customer_disclosure and prepared.customer_disclosure
            and (result := self._answer_source_bound(
                prepared, trace, control, "customer_disclosure", customer_end_use,
            ))
        ):
            finish(trace, control, {"outcome": result.outcome}, [])
            return result

        if (
            self.config.presentation_reuse and self.config.verified_inventory_bridge
            and bridge_question(prepared.request.question)
            and (result := self._answer_source_bound(
                prepared, trace, control, "inventory_valuation_bridge", inventory_bridge_followup,
            ))
        ):
            finish(trace, control, {"outcome": result.outcome}, [])
            return result

        if (
            self.config.presentation_reuse and self.config.verified_inventory_days
            and prepared.presentation_prior is not None and quarter_question(prepared.request.question)
            and (result := self._answer_source_bound(
                prepared, trace, control, "inventory_quarter_boundary", inventory_quarter_boundary,
            ))
        ):
            finish(trace, control, {"outcome": result.outcome}, [])
            return result

        if (
            self.config.verified_cash_flow_basis and prepared.cash_flow_basis
            and (result := self._answer_source_bound(
                prepared, trace, control, "cash_flow_basis", cash_flow_followup,
            ))
        ):
            finish(trace, control, {"outcome": result.outcome}, [])
            return result

        if (
            self.config.presentation_reuse
            and (result := self._reuse_financial_evidence(prepared, trace, control))
        ):
            finish(trace, control, {"outcome": result.outcome}, [])
            return result

        return None

    def collect_evidence(self, prepared, turn, trace, control) -> EvidenceReceipt | TurnResult:
        """Supervisor-only retrieval port. Early exits retain the existing error/clarification contract."""
        self.record_inputs(prepared, trace)
        return self._execute_graph(prepared, turn, trace, control, evidence_only=True)

    def _execute_graph(self, prepared, turn, trace, control, *, evidence_only=False):
        from finrag.agent.runner import execute, finish

        data, final, transitions = execute(
            prepared.request,
            self.config,
            self.store,
            self.model,
            self.embedder,
            self.ce,
            trace=trace,
            control=control,
            do_generate=not evidence_only,
            prepared_plan=prepared.plan,
            conversation_planning=prepared.planning_context,
            disclosure_cutoff=prepared.cutoff,
            conversation_history=self.history_recovery,
            conversation_baselines=self.baseline_selection,
            explanation_only=prepared.explanation_only,
            supervisor_resolution=prepared.supervisor_resolution,
            comparison_sources=prepared.comparison_sources,
            finalize=False,
        )
        finish(trace, control, final, transitions)
        result = self._graph_result(prepared, turn, trace, control, data, final)
        if evidence_only and result.outcome == Outcome.RETRIEVED:
            return EvidenceReceipt(prepared, final["plan"], tuple(final["evidence"]), result)
        return result

    def write_from_evidence(self, packet, turn, trace, control, catalog):
        """Run the existing standalone answer and validation steps under Supervisor ownership."""
        from finrag.agent import nodes
        from finrag.agent.graph import wrap
        from finrag.agent.runner import finish
        from finrag.agent.state import RunContext
        from finrag.providers.traced import TracedModel

        prepared = packet.prepared
        ctx = RunContext(self.config, self.store, TracedModel(self.model, trace), self.embedder, self.ce,
                         trace, control, conversation_planning=prepared.planning_context, catalog=catalog,
                         supervisor_resolution=prepared.supervisor_resolution, explanation_only=prepared.explanation_only,
                         transitions=trace.data["agent"]["transitions"])
        evidence = list(packet.passages)
        trace.data["runtime_evidence"] = evidence
        final = {"request": prepared.request, "plan": packet.plan, "evidence": evidence,
                 "tools": trace.data["agent"]["tools"], "evidence_status": "available_unverified"}
        steps = ["calculate"] if self.config.calculation_tool and not prepared.explanation_only else []
        for name in [*steps, "answer", "validate"]:
            final.update(wrap(name, getattr(nodes, name))(final, Runtime(context=ctx)))
            if final.get("error"):
                break
        finish(trace, control, final, ctx.transitions)
        return self._graph_result(prepared, turn, trace, control, trace.data, final)

    def _graph_result(self, prepared, turn, trace, control, data, final):
        from finrag.answering.generation import ANSWER_VERSION, PRECISION_ANSWER_VERSION
        from finrag.core.files import digest

        outcome = str(final.get("outcome", "dependency_failure"))
        resolution = data.get("conversation_resolution") or {}
        intent = ResolvedIntent.model_validate(resolution["intent"]) if resolution else None
        research = data.get("plan") or {}
        answer = data.get("generation", {}).get("answer", "") if not data.get("error") else ""
        if not answer and not data.get("error"):
            answer = (data.get("metadata_response") or {}).get("answer", "")
        pending = None
        if prepared.planning_context is not None and outcome == "clarification_required":
            answer = "\n".join(research["clarification_questions"])
            choices = data.get("baseline_clarification") or {}
            pending = PendingClarification(
                id=f"clarify-{turn.id}"[:64],
                originating_turn_id=turn.id,
                scope_revision=turn.sequence,
                unresolved_fields=[
                    "comparison"
                    if choices or prepared.planning_context.comparison_status == "missing"
                    else "as_of"
                    if (data.get("conversation_cutoff") or {}).get("needs_clarification")
                    else "scope"
                ],
                question=answer,
                options=list(choices),
                baseline_options=choices,
            )
        if (
            prepared.planning_context is not None
            and research.get("action") == "insufficient_evidence"
        ):
            answer = "\n".join(research["limitations"])
        route = {
            "retrieve": "retrieve_full",
            "clarify": "clarify",
            "insufficient_evidence": "unsupported",
        }.get(research.get("action"), "not_resolved")
        metadata = data.get("metadata_response") or {}
        if metadata.get("source") == "verified_saved_annual_difference":
            route = "reuse_evidence"
        presentation = None
        if self.config.presentation_reuse and outcome == "answered":
            from psycopg import Error

            with trace.stage("presentation_capture", {"citation_count": len(data.get("runtime_evidence", []))}) as stage:
                try:
                    presentation = capture_presentation(data, self.store)
                except Error:
                    stage["outputs"] = {"captured": False, "reason": "source_metadata_unavailable"}
                else:
                    stage["outputs"] = {"captured": presentation is not None}
        return TurnResult(
            outcome=outcome,
            billing_unknown=bool(control.held.keys() - {control.headroom_id}),
            answer=answer,
            resolved_intent=intent,
            comparison_definition=data.get("comparison_definition"),
            report_document_ids=observed_report_ids(data),
            resolved_question=intent.question if intent else prepared.request.question,
            retained_result_ids=resolution.get("retained_result_ids", [])
            if answer and not pending
            else [],
            pending=pending,
            pending_action="replace" if pending else "clear" if answer else "keep",
            route=route,
            reason=prepared.resolution.reason,
            search_queries=[r["query"] for r in data.get("search_records", []) if "query" in r],
            presentation=presentation,
            config_id=digest(self.config.model_dump_json()),
            prompt_id=(data.get("generation") or {}).get("prompt_version")
            or (PRECISION_ANSWER_VERSION if self.config.calculation_tool else ANSWER_VERSION),
            error_code=(data.get("error") or {}).get("code"),
        )
