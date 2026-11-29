"""Typed synthetic receipts and injected ports, kept separate from evaluation verdicts."""

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal

from pydantic import Field, model_validator

from finrag.agent.conversation import MemoryView
from finrag.agent.conversation_mock import FixtureSources, MockConversationPolicy
from finrag.agent.planner import Contract
from finrag.agent.state import ScopePatch
from finrag.core.files import digest


class SummaryReceipt(Contract):
    text: str = Field(max_length=12000)
    anchor_keys: list[str] = Field(min_length=1, max_length=100)
    recent_turns: int = Field(default=2, ge=0, le=20)
    version: str = "fixed-summary-v1"


class Grade(Contract):
    candidate_id: str = Field(min_length=1, max_length=64)
    grade: int = Field(ge=0, le=4)


class CachedGradeProbe(Contract):
    grades: list[Grade] = Field(min_length=1, max_length=80)
    top_k: int = Field(default=2, ge=1, le=80)
    historical_list_usd: Decimal = Field(default=Decimal(0), ge=0, le=5)

    @model_validator(mode="after")
    def unique_candidates(self):
        if len({r.candidate_id for r in self.grades}) != len(self.grades):
            raise ValueError("duplicate_cached_candidate")
        return self


class EnvironmentReceipt(Contract):
    source_change: str | None = Field(default=None, pattern=r"^(publication|hash|remove)$")
    source_year: int = 2024
    fault: str | None = Field(default=None, pattern=r"^(prepare|dispatch|cancel)$")
    route: str | None = Field(default=None, pattern=r"^(unsupported|clarify)$")
    summary: SummaryReceipt | None = None
    cached_probe: CachedGradeProbe | None = None
    simulated_usd: Decimal = Field(default=Decimal(0), ge=0, le=5)


class VisibleTurn(Contract):
    message: str = Field(min_length=1, max_length=16000)
    scope_patch: ScopePatch = Field(default_factory=ScopePatch)
    interaction: str = Field(default="message", pattern=r"^(message|format|topic_switch)$")
    confirmation: str = Field(default="none", pattern=r"^(none|current|stale)$")


class ExpectedBehavior(Contract):
    outcome: str
    scope_years: list[int] | None = None
    evidence_years: list[int] | None = None
    query_count: int | None = Field(default=None, ge=0)
    pending: bool | None = None
    rejection_codes: list[str] = Field(default_factory=list)
    forbidden_answer_fragments: list[str] = Field(default_factory=list)
    memory_contains: str | None = None


class FixtureTurn(Contract):
    id: str = Field(pattern=r"^[a-z0-9_-]{1,64}$")
    visible: VisibleTurn
    environment: EnvironmentReceipt = Field(default_factory=EnvironmentReceipt)
    expected: ExpectedBehavior


class FixtureDialogue(Contract):
    id: str = Field(pattern=r"^[a-z0-9_-]{1,64}$")
    category: str
    fault_test: bool = False
    as_of: date = date(2026, 11, 16)
    turns: list[FixtureTurn] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_turns(self):
        if len({t.id for t in self.turns}) != len(self.turns):
            raise ValueError("duplicate_fixture_turn")
        return self


class FoundationSet(Contract):
    version: str
    observation_mode: str = Field(pattern=r"^synthetic_foundation_contracts$")
    dialogues: list[FixtureDialogue] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_dialogues(self):
        if len({d.id for d in self.dialogues}) != len(self.dialogues):
            raise ValueError("duplicate_fixture_dialogue")
        return self


def summary_view(receipt, history, events):
    """Current fixed receipt + actual prior turns only; no model or algorithm selection."""
    by_key = {t.input.client_key: t for t in history if t.status == "completed"}
    if not set(receipt.anchor_keys) <= by_key.keys():
        events.append(
            {"kind": "summary_hook", "status": "rejected", "reason": "missing_or_future_anchor"}
        )
        return MemoryView(
            policy_id="fixed-summary-hook",
            version=receipt.version,
            error_code="missing_or_future_anchor",
        )
    recent = history[-receipt.recent_turns :] if receipt.recent_turns else []
    messages = [
        {"user": t.input.raw_message, "assistant": t.result.answer if t.result else None}
        for t in recent
    ]
    text = receipt.text + "\nRECENT ACTUAL TURNS:\n" + json.dumps(messages, ensure_ascii=False)
    if len(text) > 24000:
        events.append(
            {"kind": "summary_hook", "status": "rejected", "reason": "memory_budget_exceeded"}
        )
        return MemoryView(
            policy_id="fixed-summary-hook",
            version=receipt.version,
            error_code="memory_budget_exceeded",
        )
    events.append(
        {
            "kind": "summary_hook",
            "status": "accepted",
            "anchor_count": len(receipt.anchor_keys),
            "recent_turn_count": len(recent),
            "characters": len(text),
            "model_calls": 0,
        }
    )
    ids = list(
        dict.fromkeys([*[by_key[k].id for k in receipt.anchor_keys], *[t.id for t in recent]])
    )
    return MemoryView(
        policy_id="fixed-summary-hook", version=receipt.version, source_turn_ids=ids, text=text
    )


def cached_probe(receipt):
    ranked = sorted(receipt.grades, key=lambda g: (-g.grade, g.candidate_id))
    return {
        "kind": "cached_grade_probe",
        "receipt_origin": "synthetic_fixed_receipt",
        "mode": "component_only_not_used_by_runtime",
        "selected_ids": [g.candidate_id for g in ranked[: receipt.top_k]],
        "historical_list_usd": str(receipt.historical_list_usd),
        "new_api_cost_usd": "0",
        "measured_savings": None,
    }


class FixedReceiptPorts:
    """Fixture-only injected ports. This object never receives ExpectedBehavior/future turns."""

    def __init__(self, repository, owner_id):
        self.repository, self.owner_id = repository, owner_id
        self.sources = FixtureSources()
        self.base = MockConversationPolicy(repository, owner_id, self.sources)
        self.current = EnvironmentReceipt()
        self.events = []

    def configure(self, current):
        self.current, self.events = current, []
        key = f"fixture-block-{current.source_year}"
        block = self.sources.blocks.get(key)
        if current.source_change == "remove":
            self.sources.blocks.pop(key, None)
        elif block and current.source_change:
            field = "publication_id" if current.source_change == "publication" else "document_hash"
            self.sources.blocks[key] = block.model_copy(
                update={field: digest(getattr(block, field) + ":v2")}
            )
        if current.cached_probe:
            self.events.append(cached_probe(current.cached_probe))

    def prepare(self, conversation, turn):
        if self.current.fault == "prepare":
            raise RuntimeError("injected_offline_prepare_failure")
        prepared = self.base.prepare(conversation, turn)
        if self.current.route:
            prepared = replace(
                prepared,
                decision=prepared.decision.model_copy(
                    update={
                        "route": self.current.route,
                        "policy_id": "fixed-boundary-receipt",
                        "reason": "Injected boundary receipt, not a measured semantic router",
                    }
                ),
            )
        if self.current.summary:
            history = self.repository.history(conversation.id, self.owner_id, limit=100)
            # Exclude the newly admitted running turn and never append a gold assistant answer.
            history = [t for t in history if t.status != "running"]
            prepared = replace(
                prepared, memory=summary_view(self.current.summary, history, self.events)
            )
        return prepared

    def __call__(self, *args):
        return self.base(*args)
