"""Durable conversation coordinator with explicitly injected execution ports."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langsmith import tracing_context
from pydantic import Field

from finrag.agent.conversation_planning import (
    ConversationPlanningContext,
    build_planning_context,
    observed_report_ids,
)
from finrag.agent.planner import Contract, Plan, Request
from finrag.agent.policy import RunControl, RunPolicy, bind_control, terminal_failure
from finrag.agent.state import (
    Conversation,
    ConversationTurn,
    PendingClarification,
    ResolvedIntent,
    TurnInput,
    TurnResult,
    apply_comparison_patch,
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


def prepare_research_turn(conversation, turn, history, *, eligible_results=()):
    """Opt-in preparation for callers injecting the existing research executor."""
    context = build_planning_context(conversation, turn, history, eligible_results=eligible_results)
    scope = turn.input.scope_patch.apply(conversation.scope)
    raw = turn.input.raw_message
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
            route="retrieve_full",
            reason="The inner plan decides whether to retrieve or clarify.",
        ),
        planning_context=context,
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
        return {"phase": "prepared"}

    def execute(state, runtime: Runtime[ConversationContext]):
        ctx = runtime.context
        with ctx.trace.stage("conversation_execute", {"turn_id": ctx.turn.id}) as stage:
            ctx.control.enter_node("conversation_execute")
            ctx.result = TurnResult.model_validate(
                ctx.execute(ctx.prepared, ctx.turn, ctx.trace, ctx.control)
            )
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
                    billing_unknown=bool(control.held),
                )
            finally:
                from finrag.agent.runner import release_unused

                cleanup = release_unused(trace, control, {"outcome": result.outcome})
                if trace.data.get("cleanup_error"):
                    result = TurnResult(
                        outcome=cleanup["outcome"],
                        error_code=trace.data["cleanup_error"]["code"],
                        billing_unknown=bool(control.held),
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
            result.source_turn_ids = list(
                dict.fromkeys(
                    [
                        *ctx.prepared.memory.source_turn_ids,
                        *ctx.prepared.resolution.source_turn_ids,
                        *([anchor] if anchor else []),
                    ]
                )
            )
        result.usage = control.snapshot()
        result.observation_mode = mode
        result.duration_seconds = max(0, control.clock() - control.started)
        # Exactly one terminal application commit. DB failure leaves an active receipt.
        with trace.stage("conversation_commit", {"turn_id": turn.id}) as stage:
            completed = self.repository.complete(c.id, owner_id, turn.id, token, result)
            stage["outputs"] = {
                "state_after": self.repository.get(c.id, owner_id).model_dump(
                    mode="json", exclude={"owner_id"}
                ),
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

    def __init__(self, config, store, model, embedder, ce=None):
        self.config, self.store, self.model, self.embedder, self.ce = (
            config,
            store,
            model,
            embedder,
            ce,
        )

    def __call__(self, prepared, turn, trace, control):
        from finrag.agent.runner import execute, finish

        if prepared.plan is None and prepared.planning_context is None:
            raise ValueError("trusted_prepared_plan_required")
        trace.data["inputs"].update(
            original_question=prepared.request.question,
            reading_context=prepared.request.reading_context,
            confirmed_context=prepared.request.confirmed_context,
            as_of=str(prepared.request.as_of),
        )
        trace.data["config"] = self.config.model_dump(mode="json")
        data, final, transitions = execute(
            prepared.request,
            self.config,
            self.store,
            self.model,
            self.embedder,
            self.ce,
            trace=trace,
            control=control,
            prepared_plan=prepared.plan,
            conversation_planning=prepared.planning_context,
            finalize=False,
        )
        finish(trace, control, final, transitions)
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
            pending = PendingClarification(
                id=f"clarify-{turn.id}"[:64],
                originating_turn_id=turn.id,
                scope_revision=turn.sequence,
                unresolved_fields=[
                    "comparison"
                    if prepared.planning_context.comparison_status == "missing"
                    else "as_of"
                    if (data.get("conversation_cutoff") or {}).get("needs_clarification")
                    else "scope"
                ],
                question=answer,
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
            config_id=digest(self.config.model_dump_json()),
            prompt_id=PRECISION_ANSWER_VERSION if self.config.calculation_tool else ANSWER_VERSION,
            error_code=(data.get("error") or {}).get("code"),
        )
