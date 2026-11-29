"""Conversation contracts, not a semantic rewrite or financial-quality benchmark."""

import pytest
from pydantic import ValidationError

from finrag.agent.planner import ConfirmedContext
from finrag.agent.state import Conversation, EvidenceRef, ScopePatch, TurnInput
from finrag.serving.conversations import namespace


def test_explicit_scope_patch_roundtrip_clear_and_provenance_boundary():
    old = ConfirmedContext(ticker="ACME", report_years=[2024], excluded_tickers=["OTHER"])
    patch = ScopePatch(set={"report_years": [2025]}, clear=["excluded_tickers"])
    patch = ScopePatch.model_validate_json(patch.model_dump_json())
    assert patch.set.model_fields_set == {"report_years"}
    new = patch.apply(old)
    assert new.ticker == "ACME" and new.report_years == [2025] and not new.excluded_tickers
    assert old.report_years == [2024] and old.excluded_tickers == ["OTHER"]
    c = Conversation(
        id="c1",
        owner_id="local",
        created_at="2026-11-16",
        default_as_of="2024-02-21",
        scope=new,
        scope_sources={"report_years": "t2"},
    )
    assert Conversation.model_validate_json(c.model_dump_json()) == c
    assert "control" not in c.model_dump() and "model" not in c.model_dump()
    with pytest.raises(ValidationError):
        Conversation(**{**c.model_dump(), "client": object()})
    for data in [{"clear": ["unknown"]}, {"set": {"ticker": "ACME"}, "clear": ["ticker"]}]:
        with pytest.raises(ValidationError):
            ScopePatch(**data)
    with pytest.raises(ValidationError):
        TurnInput(client_key="k", expected_revision=0, raw_message="   ")


def test_evidence_source_span_and_namespace_are_bounded():
    e = {
        "id": "e",
        "source_turn_id": "t",
        "document_id": "d",
        "accession": "a",
        "document_hash": "a" * 64,
        "publication_id": "p",
        "filed_at": "2024-02-21",
        "block_id": "b",
        "start": 4,
        "end": 9,
        "report_fy": 2024,
    }
    assert EvidenceRef(**e).actual_period is None
    with pytest.raises(ValidationError):
        EvidenceRef(**{**e, "end": 3})
    for name in ["finrag_live_ready", "public", "finrag_conversations;DROP SCHEMA public"]:
        with pytest.raises(ValueError, match="namespace"):
            namespace(name)


def test_trusted_handoff_reuses_trace_control_and_validates_plan(monkeypatch, tmp_path):
    from test_agent_graph import setup_receipts

    from finrag.agent import nodes
    from finrag.agent.runner import execute, lifecycle
    from finrag.serving.config import ServingConfig

    request, store, model = setup_receipts(monkeypatch, tmp_path)
    prepared_plan, _ = nodes.plan_request()
    temporal_scope = {
        "analysis_period": "FY2025",
        "source": "user_question",
        "source_quote": "FY2025",
        "rationale": "Explicit user period preserved",
    }
    # Revalidate as a typed plan; dataclass injection does not bypass the existing guards.
    from finrag.agent.planner import Plan

    prepared_plan = Plan.model_validate(
        {**prepared_plan.model_dump(), "temporal_scope": temporal_scope}
    )
    monkeypatch.setattr(nodes, "plan_request", lambda *a: pytest.fail("duplicate planner call"))
    trace, control = lifecycle(request, ServingConfig(), query_id="handoff")
    control.provider_calls_enabled = False
    data, final, transitions = execute(
        request,
        ServingConfig(),
        store,
        model(),
        None,
        trace=trace,
        control=control,
        prepared_plan=prepared_plan,
        finalize=False,
    )
    assert data is trace.data and final["outcome"] == "answered"
    assert "agent" not in trace.data  # Conversation owner finalizes once, not inner runner.
    assert control.node_count == len(transitions) and control.model_calls == 1
    prepared_plan.companies[0].ticker = "NOT_IN_CATALOG"
    _, final, _ = execute(
        request, ServingConfig(), store, model(), None, prepared_plan=prepared_plan, finalize=False
    )
    assert final["outcome"] == "invalid_result"
