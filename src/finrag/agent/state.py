"""Per-run business state; live clients and credentials belong in RunContext."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypedDict

from pydantic import (
    AfterValidator,
    Field,
    StringConstraints,
    field_serializer,
    model_serializer,
    model_validator,
)

from finrag.agent.planner import ConfirmedContext, Contract, Plan, Request
from finrag.core.models import Hit

if TYPE_CHECKING:
    from finrag.agent.conversation_baselines import BaselineSelection
    from finrag.agent.conversation_cutoff import CutoffDecision
    from finrag.agent.conversation_history import HistoryRecovery
    from finrag.agent.conversation_planning import ConversationPlanningContext


class Outcome(StrEnum):
    ANSWERED = "answered"
    PARTIAL = "partial_answer"
    RETRIEVED = "retrieved"
    CLARIFY = "clarification_required"
    INSUFFICIENT = "insufficient_evidence"
    DEPENDENCY = "dependency_failure"
    INVALID = "invalid_result"
    BUDGET = "budget_exhausted"
    CANCELLED = "cancelled"
    TIMEOUT = "deadline_exceeded"


class ToolResult(TypedDict):
    operation_id: str
    tool: str
    status: Literal["ok", "empty", "error"]
    output_fields: list[str]
    error: dict[str, str] | None


class RunState(TypedDict, total=False):
    query_id: str
    request: Request
    original_plan: Plan
    plan: Plan
    catalog_fingerprint: str
    records: list[dict]
    ranked: list[Hit]
    selected: list[Hit]
    evidence: list[dict]
    context_metadata: dict
    evidence_status: Literal["available_unverified", "empty"]
    generation: dict
    calculation_results: dict
    status: str
    outcome: Outcome
    error: dict[str, str]
    tools: list[ToolResult]


@dataclass
class RunContext:
    """Request-local dependency injection; never placed in graph state/checkpoints."""

    config: Any
    store: Any
    model: Any
    embedder: Any
    ce: Any
    trace: Any
    control: Any
    do_generate: bool = True
    prepared_plan: Plan | None = None
    conversation_planning: ConversationPlanningContext | None = None
    conversation_cutoff: CutoffDecision | None = None
    conversation_history: HistoryRecovery | None = None
    conversation_baselines: BaselineSelection | None = None
    explanation_only: bool = False
    supervisor_resolution: Any = None
    comparison_sources: ComparisonSources | None = None
    catalog: Any = None
    retriever: Any = None
    transitions: list[dict] = field(default_factory=list)

    @property
    def data(self):
        return self.trace.data


# Durable contracts contain JSON data only; clients, candidates and RunControl stay ephemeral.
class ScopePatch(Contract):
    set: ConfirmedContext = Field(default_factory=ConfirmedContext)
    clear: list[str] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def declared_fields_only(self):
        fields = set(ConfirmedContext.model_fields)
        if not set(self.clear) <= fields or set(self.clear) & self.set.model_fields_set:
            raise ValueError("invalid_scope_patch")
        return self

    @field_serializer("set")
    def serialize_explicit_patch(self, value):
        # Preserve unset versus explicit null across PostgreSQL/checkpoint roundtrips.
        return value.model_dump(mode="json", exclude_unset=True)

    def apply(self, scope: ConfirmedContext) -> ConfirmedContext:
        data = scope.model_dump(mode="json", exclude_unset=True)
        for key in self.clear:
            data.pop(key, None)
        data.update(self.set.model_dump(mode="json", exclude_unset=True))
        return ConfirmedContext.model_validate(data)


class PendingClarification(Contract):
    id: str = Field(min_length=1, max_length=64)
    originating_turn_id: str = Field(min_length=1, max_length=64)
    scope_revision: int = Field(ge=0)
    unresolved_fields: list[str] = Field(min_length=1, max_length=16)
    question: str = Field(min_length=1, max_length=4000)
    options: list[str] = Field(default_factory=list, max_length=16)
    option_patches: dict[str, ScopePatch] = Field(default_factory=dict)
    baseline_options: dict[str, str] = Field(default_factory=dict)

    @model_serializer(mode="wrap")
    def serialize_baseline_options(self, serialize):
        data = serialize(self)
        if not self.baseline_options:
            data.pop("baseline_options", None)
        return data


class EvidenceRef(Contract):
    id: str = Field(min_length=1, max_length=128)
    source_turn_id: str = Field(min_length=1, max_length=64)
    document_id: str = Field(min_length=1, max_length=128)
    accession: str = Field(min_length=1, max_length=128)
    document_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    publication_id: str = Field(min_length=1, max_length=128)
    filed_at: date
    block_id: str = Field(min_length=1, max_length=128)
    chunk_id: str | None = Field(default=None, max_length=128)
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    report_fy: int
    actual_period: str | None = Field(default=None, max_length=128)
    unit: str | None = Field(default=None, max_length=128)
    currency: str | None = Field(default=None, max_length=32)
    basis: str | None = Field(default=None, max_length=128)
    validation_version: str = Field(default="unvalidated", max_length=64)
    quote_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def ordered_span(self):
        if self.end <= self.start:
            raise ValueError("invalid_source_span")
        return self


class PresentationSpan(Contract):
    block_id: str
    start: int = Field(ge=0)
    end: int = Field(gt=0)


class PresentationCitation(Contract):
    document_id: str
    document_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    publication_id: str
    chunk_id: str
    spans: list[PresentationSpan] = Field(min_length=1, max_length=32)


@dataclass(frozen=True)
class ComparisonSources:
    """Request-local, server-validated citations. No previous answer text."""

    as_of: date
    citations: tuple[PresentationCitation, ...]


MAX_PRESENTATION_ITEMS = 24


class PresentationSnapshot(Contract):
    as_of: date
    statements: list[str] = Field(min_length=1, max_length=MAX_PRESENTATION_ITEMS)
    citations: dict[str, PresentationCitation] = Field(min_length=1, max_length=MAX_PRESENTATION_ITEMS)


def _distinct_members(items: list[str]) -> list[str]:
    if len(items) == 1 or len({name.casefold() for name in items}) != len(items) or len(" + ".join(items)) > 200:
        raise ValueError("invalid_business_members")
    return items


BusinessMembers = Annotated[
    list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]],
    Field(max_length=4), AfterValidator(_distinct_members),
]


class ComparisonBasis(Contract):
    """A confirmed comparison definition. Financial values are read from sources."""

    ticker: str = Field(min_length=1, max_length=32)
    metric: str = Field(min_length=1, max_length=200)
    business_scope: str = Field(min_length=1, max_length=200)
    business_members: BusinessMembers = Field(default_factory=list, exclude_if=lambda x: not x)
    base_fiscal_year: int = Field(ge=1900, le=9999)
    presentation: Literal["reported", "restated"]
    source_document_id: str | None = Field(default=None, max_length=128)
    unit: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def consistent_group(self):
        if self.business_members and self.business_scope != " + ".join(self.business_members):
            raise ValueError("comparison_group_mismatch")
        return self


class ComparisonPatch(Contract):
    set: ComparisonBasis | None = None
    clear: bool = False

    @model_validator(mode="after")
    def one_operation(self):
        if self.clear == (self.set is not None):
            raise ValueError("exactly_one_comparison_patch_operation_required")
        return self


class SavedComparison(Contract):
    basis: ComparisonBasis
    confirmed_in_turn_id: str = Field(min_length=1, max_length=64)
    source_pin: PresentationCitation | None = None


class SavedBaseline(SavedComparison):
    id: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, min_length=1, max_length=80)
    currency: str | None = Field(default=None, min_length=1, max_length=16)
    superseded_by: str | None = Field(default=None, min_length=1, max_length=64)


class BaselineRegistry(Contract):
    entries: dict[str, SavedBaseline] = Field(default_factory=dict, max_length=64)
    defaults: dict[str, str] = Field(default_factory=dict, max_length=64)

    @model_validator(mode="after")
    def valid_references(self):
        if any(key != baseline.id for key, baseline in self.entries.items()):
            raise ValueError("baseline_id_mismatch")
        if not set(self.defaults.values()) <= self.entries.keys():
            raise ValueError("unknown_baseline_default")
        return self


class BaselineMutation(Contract):
    action: Literal["save", "save_default", "replace_default", "clear"]
    authorization: str = Field(min_length=1, max_length=400)
    year_anchor: str | None = Field(default=None, min_length=1, max_length=100)
    entry: SavedBaseline | None = None
    target_id: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def valid_action(self):
        if (self.action == "clear") != (self.entry is None):
            raise ValueError("invalid_baseline_mutation_entry")
        if (self.action in {"clear", "replace_default"}) != (self.target_id is not None):
            raise ValueError("invalid_baseline_mutation_target")
        return self


def apply_comparison_patch(previous, patch, turn_id, *, topic_switch=False):
    """Update durable user intent only from an explicit typed patch or a topic switch."""
    if patch is not None and patch.set is not None:
        return SavedComparison(basis=patch.set, confirmed_in_turn_id=turn_id)
    if topic_switch or (patch is not None and patch.clear):
        return None
    return previous


class Conversation(Contract):
    id: str = Field(min_length=1, max_length=64)
    owner_id: str = Field(min_length=1, max_length=128)
    revision: int = Field(default=0, ge=0)
    status: Literal["ready", "reconciliation_required"] = "ready"
    created_at: str
    default_as_of: date
    scope: ConfirmedContext = Field(default_factory=ConfirmedContext)
    scope_sources: dict[str, str] = Field(default_factory=dict)
    peer_turn_id: str | None = Field(default=None, min_length=1, max_length=64, exclude_if=lambda v: v is None)
    comparison_baseline: SavedComparison | None = None
    baseline_registry: BaselineRegistry | None = None
    summary: str = Field(default="", max_length=24000)
    summary_version: str | None = None
    summary_through_turn: int = Field(default=0, ge=0)
    pending: PendingClarification | None = None
    active_turn_id: str | None = None

    @model_serializer(mode="wrap")
    def serialize_baseline_registry(self, serialize):
        data = serialize(self)
        if self.baseline_registry is None:
            data.pop("baseline_registry", None)
        return data


class TurnInput(Contract):
    client_key: str = Field(min_length=1, max_length=128)
    expected_revision: int = Field(ge=0)
    raw_message: str = Field(min_length=1, max_length=16000)
    scope_patch: ScopePatch = Field(default_factory=ScopePatch)
    comparison_patch: ComparisonPatch | None = None
    clarification_id: str | None = Field(default=None, max_length=64)
    interaction: Literal["message", "format", "topic_switch"] = "message"

    @model_validator(mode="after")
    def nonblank(self):
        if not self.raw_message.strip():
            raise ValueError("message_must_not_be_blank")
        return self


class ResolvedIntent(Contract):
    """A turn's interpretation, never an explicit confirmation or a financial fact."""

    question: str = Field(min_length=1, max_length=1600)
    tickers: list[str] = Field(max_length=12)
    fact_years: list[int] = Field(default_factory=list, max_length=20)
    metric: str | None = Field(default=None, max_length=200)
    business_scope: str | None = Field(default=None, max_length=200)
    business_members: BusinessMembers = Field(default_factory=list, exclude_if=lambda x: not x)
    formula: str | None = Field(default=None, max_length=500)
    unit: str | None = Field(default=None, max_length=64)
    history_source_turn_ids: list[str] = Field(default_factory=list, max_length=2)
    comparison_source_turn_id: str | None = Field(default=None, max_length=64)
    # Only needs asking for the first change within an annual period.
    onset_measures: dict[str, Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=100)]] = Field(
        default_factory=dict, max_length=16, exclude_if=lambda x: not x,
    )

    @model_validator(mode="before")
    @classmethod
    def remove_redundant_single_member(cls, value):
        """A repeated single scope adds no information. Never merge different names."""
        if isinstance(value, dict):
            scope, members = value.get("business_scope"), value.get("business_members")
            if (isinstance(scope, str) and scope.strip() and isinstance(members, list)
                    and len(members) == 1 and isinstance(members[0], str)
                    and scope.strip().casefold() == members[0].strip().casefold()):
                return {**value, "business_members": []}
        return value


class RankedIssuer(Contract):
    ticker: str = Field(min_length=1, max_length=32)
    year: int = Field(ge=1900, le=9999)
    document_id: str = Field(min_length=1, max_length=128)
    document_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class PeerOrder(Contract):
    """Observed result for resolving references, never a substitute for a financial fact."""
    metric: str = Field(min_length=1, max_length=64)
    higher: RankedIssuer
    lower: RankedIssuer
    explained_issuer: str | None = Field(default=None, exclude_if=lambda x: x is None)


class TurnResult(Contract):
    peer_order: PeerOrder | None = None
    outcome: Outcome
    answer: str = Field(default="", max_length=64000)
    resolved_question: str = Field(default="", max_length=16000)
    search_queries: list[str] = Field(default_factory=list, max_length=192)
    resolved_intent: ResolvedIntent | None = None
    comparison_document_hash: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda v: v is None,
    )
    comparison_definition: ComparisonBasis | None = None
    baseline_mutation: BaselineMutation | None = None
    layered_memory: bool = False
    report_document_ids: list[str] = Field(default_factory=list, max_length=256)
    retained_result_ids: list[str] = Field(default_factory=list, max_length=12)
    route: str = Field(default="not_resolved", max_length=64)
    reason: str = Field(default="", max_length=1000)
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=100)
    artifact_refs: list[str] = Field(default_factory=list, max_length=32)
    usage: dict[str, Any] = Field(default_factory=dict)
    error_code: str | None = Field(default=None, max_length=128)
    billing_unknown: bool = False
    duration_seconds: float = Field(default=0, ge=0)
    policy_id: str = Field(default="foundation-fixture-v1", max_length=128)
    policy_versions: dict[str, str] = Field(default_factory=dict)
    source_turn_ids: list[str] = Field(default_factory=list, max_length=100)
    disclosure_as_of: date | None = None
    config_id: str | None = Field(default=None, max_length=128)
    prompt_id: str | None = Field(default=None, max_length=128)
    pending: PendingClarification | None = None
    pending_action: Literal["keep", "clear", "replace"] = "keep"
    evidence_checks: list[dict] = Field(default_factory=list, max_length=100)
    citation_map: dict[str, dict] = Field(default_factory=dict)
    presentation: PresentationSnapshot | None = None
    observation_mode: str = "offline_contract_fixture"

    @model_serializer(mode="wrap")
    def serialize_baseline_operation(self, serialize):
        data = serialize(self)
        if self.peer_order is None:
            data.pop("peer_order", None)
        if self.baseline_mutation is None:
            data.pop("baseline_mutation", None)
        if not self.layered_memory:
            data.pop("layered_memory", None)
        if self.disclosure_as_of is None:
            data.pop("disclosure_as_of", None)
        return data


# Also used by the PostgreSQL query before applying the history window.
CONTEXT_OUTCOMES = (
    Outcome.ANSWERED, Outcome.PARTIAL, Outcome.RETRIEVED, Outcome.CLARIFY, Outcome.INSUFFICIENT,
)


class ConversationTurn(Contract):
    id: str
    conversation_id: str
    sequence: int = Field(ge=1)
    input: TurnInput
    status: Literal["running", "completed", "interrupted"] = "running"
    started_at: str
    ended_at: str | None = None
    result: TurnResult | None = None

    @property
    def can_update_context(self) -> bool:
        """Allow committed setup messages and valid responses, including evidence limits."""
        return self.status == "completed" and (
            self.result is None
            or (self.result.outcome in CONTEXT_OUTCOMES and not self.result.error_code)
        )

    @property
    def eligible_for_context(self) -> bool:
        """A plain user question can survive a failed execution, never a rolled-back edit."""
        if self.can_update_context:
            return True
        request = self.input
        return (
            self.status == "completed" and self.result is not None
            and self.result.outcome != Outcome.CANCELLED
            and request.interaction == "message" and not request.clarification_id
            and request.comparison_patch is None
            and not request.scope_patch.set.model_fields_set and not request.scope_patch.clear
        )

    def context_view(self) -> ConversationTurn:
        """Project a visible message without exposing a failed answer to workers."""
        if not self.eligible_for_context:
            raise ValueError("ineligible_history_turn")
        if self.can_update_context:
            return self
        result = self.result
        # A partial result can identify a user-defined formula for recomputation.
        # Never transfer its amounts, evidence, presentation or confirmed state.
        view = TurnResult(outcome=result.outcome, error_code=result.error_code)
        if result.outcome == Outcome.PARTIAL:
            view.prompt_id = result.prompt_id
            view.resolved_intent = result.resolved_intent
            view.report_document_ids = result.report_document_ids
            view.disclosure_as_of = result.disclosure_as_of
        return self.model_copy(update={"result": view})
