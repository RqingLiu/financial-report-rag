"""Offline execution with real disposable PostgreSQL persistence; no model requests."""

import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from uuid import uuid4

import httpx
import pytest
from psycopg import sql

from finrag.agent.conversation import (
    ConversationCoordinator,
    MemoryView,
    PreparedTurn,
    Resolution,
    RetrievalDecision,
)
from finrag.agent.planner import Request
from finrag.agent.policy import RunPolicy
from finrag.agent.state import ScopePatch, TurnInput, TurnResult
from finrag.core.config import settings
from finrag.providers.llm import Budget, PaidClient
from finrag.serving.conversations import ConversationConflict, ConversationRepository

pytestmark = pytest.mark.skipif(
    os.getenv("FINRAG_CONVERSATION_INTEGRATION") != "1",
    reason="opt-in disposable conversation PostgreSQL tests",
)


@pytest.fixture
def repo(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("external HTTP is forbidden in foundation tests")

    monkeypatch.setattr(httpx.Client, "send", forbidden)
    schema = "finrag_conversations_t" + uuid4().hex
    r = ConversationRepository(settings().database_url.get_secret_value(), schema)
    try:
        assert r.setup(dry_run=True)["tables"] == [
            "conversations",
            "conversation_turns",
            "conversation_evidence",
        ]
        assert r.inspect()["tables"] == []  # Constructor/dry run perform no DDL.
        assert "checkpoints" in r.setup()["tables"]
        r.setup()  # Idempotent explicit setup.
        yield r
    finally:
        r.connection.execute(
            sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
        )
        r.close()


def message(key="k", revision=0, **kwargs):
    return TurnInput(
        client_key=key, expected_revision=revision, **{"raw_message": "fixture question", **kwargs}
    )


def prepare(c, t):
    scope = t.input.scope_patch.apply(c.scope)
    return PreparedTurn(
        Request(
            question=t.input.raw_message,
            as_of=scope.as_of or c.default_as_of,
            confirmed_context=scope.model_dump(mode="json", exclude_unset=True),
        ),
        MemoryView(policy_id="fixture", version="1"),
        Resolution(
            policy_id="fixture",
            version="1",
            resolved_question=t.input.raw_message,
            reason="explicit offline fixture; no semantic resolver",
        ),
        RetrievalDecision(
            policy_id="fixture", version="1", route="retrieve_full", reason="fixture"
        ),
    )


def test_atomic_commit_restart_history_scope_and_ownership(repo):
    c = repo.create("owner", "2024-02-21")
    t, token = repo.admit(
        c.id, "owner", message(scope_patch=ScopePatch(set={"report_years": [2024]}))
    )
    bad = TurnResult(
        outcome="answered",
        evidence=[
            {
                "id": "e",
                "source_turn_id": "foreign",
                "document_id": "d",
                "accession": "a",
                "document_hash": "a" * 64,
                "publication_id": "p",
                "filed_at": "2024-02-21",
                "block_id": "b",
                "start": 0,
                "end": 2,
                "report_fy": 2024,
            }
        ],
    )
    with pytest.raises(ValueError, match="foreign_evidence"):
        repo.complete(c.id, "owner", t.id, token, bad)
    assert repo.get(c.id, "owner").revision == 0
    assert repo.turn(c.id, "owner", t.id).status == "running"
    bad.evidence[0].source_turn_id = t.id
    repo.complete(c.id, "owner", t.id, token, bad)
    again = ConversationRepository(settings().database_url.get_secret_value(), repo.schema)
    try:
        restored = again.get(c.id, "owner")
        assert restored.scope.report_years == [2024] and restored.revision == 1
        assert restored.scope_sources["report_years"] == t.id
        assert again.history(c.id, "owner", after=0, limit=1)[0].result == bad
        assert again.history(c.id, "owner", after=1) == []
        with pytest.raises(ConversationConflict, match="not_found"):
            again.history(c.id, "other-owner")
    finally:
        again.close()
    # Actual new process, not a second in-memory object; secrets remain in local settings.
    script = """
import sys
from finrag.core.config import settings
from finrag.serving.conversations import ConversationRepository
r=ConversationRepository(settings().database_url.get_secret_value(),sys.argv[1])
try:
 c=r.get(sys.argv[2],'owner')
 assert c.revision==1 and c.scope.report_years==[2024]
 assert len(r.history(c.id,'owner'))==1
finally:r.close()
"""
    subprocess.run(
        [os.sys.executable, "-c", script, repo.schema, c.id],
        check=True,
        capture_output=True,
        timeout=15,
    )


def test_idempotency_revision_and_two_concurrent_admissions(repo):
    c = repo.create("owner", "2024-02-21")

    def submit():
        r = ConversationRepository(settings().database_url.get_secret_value(), repo.schema)
        try:
            return r.admit(c.id, "owner", message())
        finally:
            r.close()

    with ThreadPoolExecutor(2) as pool:
        a, b = list(pool.map(lambda _: submit(), range(2)))
    assert a[0].id == b[0].id and sum(token is not None for _, token in [a, b]) == 1
    with pytest.raises(ConversationConflict, match="payload_mismatch"):
        repo.admit(c.id, "owner", message(raw_message="changed"))
    with pytest.raises(ConversationConflict, match="in_progress"):
        repo.admit(c.id, "owner", message("other"))
    t, token = a if a[1] else b
    repo.complete(c.id, "owner", t.id, token, TurnResult(outcome="answered", answer="fixture"))
    assert repo.admit(c.id, "owner", message())[1] is None
    with pytest.raises(ConversationConflict, match="stale"):
        repo.admit(c.id, "owner", message("other"))


def test_graph_compact_checkpoints_reset_isolation_and_no_replay(repo):
    seen = []

    def execute(p, t, trace, control):
        seen.append((control, control.node_count, trace.data["query_id"]))
        assert p.request.as_of.isoformat() == "2024-02-21"
        control.before_sql()
        control.before_model()  # Fixed receipt only; no provider calls.
        return TurnResult(outcome="answered", answer="OFFLINE FIXTURE")

    coordinator = ConversationCoordinator(repo, prepare, execute, enabled=True)
    c, other = repo.create("owner", "2024-02-21"), repo.create("owner", "2024-02-21")
    with pytest.raises(ValueError, match="disabled"):
        ConversationCoordinator(repo, prepare, execute).submit(c.id, "owner", message())
    a = coordinator.submit(c.id, "owner", message())
    assert coordinator.submit(c.id, "owner", message()) == a and len(seen) == 1
    b = coordinator.submit(c.id, "owner", message("next", 1))
    assert a.sequence == 1 and b.sequence == 2
    assert seen[0][0] is not seen[1][0] and seen[0][1] == seen[1][1] == 2
    assert a.result.usage["sql_attempts"] == b.result.usage["sql_attempts"] == 1
    assert seen[1][0].started >= seen[0][0].started
    assert not repo.history(other.id, "owner") and repo.get(other.id, "owner").revision == 0
    with repo.checkpointer() as saver:
        state = saver.get({"configurable": {"thread_id": c.id}})["channel_values"]
        assert state["turn_id"] == b.id and state["phase"] == "executed"
        assert not {"answer", "request", "memory", "candidates", "control"} & state.keys()
        assert saver.get({"configurable": {"thread_id": other.id}}) is None
    # Separate coordinator and checkpointer connection after restart reuse committed receipt.
    second = ConversationCoordinator(
        repo, prepare, lambda *a: pytest.fail("replayed"), enabled=True
    )
    assert second.submit(c.id, "owner", message("next", 1)) == b


def test_crash_unknown_billing_and_late_worker_fenced(repo):
    c = repo.create("owner", "2024-02-21")
    t, token = repo.admit(c.id, "owner", message())  # Simulate worker dying after admission.
    assert repo.admit(c.id, "owner", message()) == (t, None)
    interrupted = repo.interrupt(c.id, "owner", t.id)
    assert interrupted.status == "interrupted" and interrupted.result.billing_unknown
    assert repo.get(c.id, "owner").status == "reconciliation_required"
    with pytest.raises(ConversationConflict, match="lease_lost"):
        repo.complete(c.id, "owner", t.id, token, TurnResult(outcome="answered"))
    with pytest.raises(ConversationConflict, match="reconciliation"):
        repo.admit(c.id, "owner", message("next", 1))


@pytest.mark.parametrize("mode", ["cancel", "deadline", "provider", "schema", "counter"])
def test_stops_errors_and_provider_guard_before_ledger_or_http(repo, tmp_path, mode):
    c = repo.create("owner", "2024-02-21")
    ledger = tmp_path / "unused.jsonl"
    tick = [0.0]
    cancel = Event()
    if mode == "cancel":
        cancel.set()

    def execute(p, t, trace, control):
        if mode == "provider":
            with httpx.Client() as client:
                return PaidClient(client, Budget(ledger)).post(
                    "https://example.test", {}, Decimal(".01"), "test", "forbidden"
                )
        if mode == "deadline":
            tick[0] = 1000
        if mode == "schema":
            return {"not_a_result": "bad"}
        if mode == "counter":
            control.before_model()
        return TurnResult(outcome="answered", answer="must not be delivered on stop")

    policy = RunPolicy(max_model_calls=0) if mode == "counter" else RunPolicy()
    co = ConversationCoordinator(repo, prepare, execute, enabled=True, policy=policy)
    r = co.submit(c.id, "owner", message(), cancelled=cancel.is_set, clock=lambda: tick[0])
    assert r.status == "completed" and r.result.answer == ""
    assert (
        r.result.outcome
        == {
            "cancel": "cancelled",
            "deadline": "deadline_exceeded",
            "provider": "dependency_failure",
            "schema": "dependency_failure",
            "counter": "budget_exhausted",
        }[mode]
    )
    assert not ledger.exists() and r.result.usage["provider_calls"] == 0
    assert r.result.duration_seconds == (1000 if mode == "deadline" else 0)


def test_unknown_hold_is_retained_and_only_policy_headroom_released(repo, tmp_path):
    ledger = Budget(tmp_path / "fixture-ledger.jsonl")
    cancel = Event()
    c = repo.create("owner", "2024-02-21")

    def execute(p, t, trace, control):
        ledger.reserve(".01", "fixture", "simulated_unknown_billing")
        assert control.headroom_id and len(control.held) == 2
        cancel.set()
        return TurnResult(outcome="answered")

    co = ConversationCoordinator(repo, prepare, execute, enabled=True)
    t = co.submit(c.id, "owner", message(), cancelled=cancel.is_set)
    assert t.result.billing_unknown and t.result.outcome == "cancelled"
    assert t.result.usage["paid_unresolved_usd"] == "0.01"
    assert ledger.snapshot()["unresolved_reserved_usd"] == "0.01"
    assert repo.get(c.id, "owner").status == "reconciliation_required"


def test_commit_failure_keeps_running_receipt_and_never_replays(repo, monkeypatch):
    c = repo.create("owner", "2024-02-21")
    seen = []

    def execute(*args):
        seen.append(1)
        return TurnResult(outcome="answered", answer="fixture")

    co = ConversationCoordinator(repo, prepare, execute, enabled=True)

    def failed_commit(*args):
        raise RuntimeError("injected commit failure")

    monkeypatch.setattr(repo, "complete", failed_commit)
    with pytest.raises(RuntimeError, match="commit failure"):
        co.submit(c.id, "owner", message())
    receipt = co.submit(c.id, "owner", message())
    assert receipt.status == "running" and len(seen) == 1
    assert repo.get(c.id, "owner").revision == 0


def test_database_failure_rolls_back_entire_terminal_commit(repo):
    from psycopg.errors import UniqueViolation

    c = repo.create("owner", "2024-02-21")
    t, token = repo.admit(c.id, "owner", message())
    e = {
        "id": "same",
        "source_turn_id": t.id,
        "document_id": "d",
        "accession": "a",
        "document_hash": "a" * 64,
        "publication_id": "p",
        "filed_at": "2024-02-21",
        "block_id": "b",
        "start": 0,
        "end": 3,
        "report_fy": 2024,
    }
    # The first evidence INSERT and terminal UPDATE succeed; the second INSERT fails.
    with pytest.raises(UniqueViolation):
        repo.complete(c.id, "owner", t.id, token, TurnResult(outcome="answered", evidence=[e, e]))
    assert repo.turn(c.id, "owner", t.id).status == "running"
    assert repo.get(c.id, "owner").revision == 0
    assert (
        repo.connection.execute("SELECT count(*) AS n FROM conversation_evidence").fetchone()["n"]
        == 0
    )


def test_policy_port_failure_and_explicit_scope_guard_stop_before_executor(repo):
    from dataclasses import replace

    c = repo.create("owner", "2024-02-21")
    for i, mode in enumerate(["port_error", "scope_change"]):

        def broken_prepare(c, t, mode=mode):
            p = prepare(c, t)
            if mode == "port_error":
                return replace(
                    p, memory=p.memory.model_copy(update={"error_code": "fixture_error"})
                )
            return replace(p, request=p.request.model_copy(update={"as_of": "2099-01-01"}))

        co = ConversationCoordinator(
            repo,
            broken_prepare,
            lambda *a: pytest.fail("executor called after invalid preparation"),
            enabled=True,
        )
        r = co.submit(c.id, "owner", message(str(i), i))
        assert r.result.outcome == "dependency_failure" and not r.result.answer


def test_validated_natural_comparison_definitions_survive_repository_restart(repo):
    c = repo.create("owner", "2026-02-20")
    subject = "Industrial Services"
    ticker = "HORIZON"
    metric = "operating profit"

    def commit(key, revision, year, *, answered=True, hypothetical=False):
        raw = f"Use {ticker} {subject} {metric} FY{year} restated as the baseline."
        if hypothetical:
            raw = "What if we " + raw.lower()
        record, lease = repo.admit(c.id, "owner", message(key, revision, raw_message=raw))
        repo.complete(
            c.id,
            "owner",
            record.id,
            lease,
            TurnResult(
                outcome="answered" if answered else "clarification_required",
                answer="Source-checked result [E1]" if answered else "Please clarify.",
                comparison_definition={
                    "ticker": ticker,
                    "metric": metric,
                    "business_scope": subject,
                    "base_fiscal_year": year,
                    "presentation": "restated",
                },
                resolved_intent={
                    "question": raw,
                    "tickers": [ticker],
                    "fact_years": [year],
                    "metric": metric,
                    "business_scope": subject,
                },
            ),
        )
        return record

    recorded = commit("seed", 0, 2023)
    commit("unsuccessful", 1, 2024, answered=False)
    commit("hypothetical", 2, 2025, hypothetical=True)
    reopened = ConversationRepository(settings().database_url.get_secret_value(), repo.schema)
    try:
        anchor = reopened.get(c.id, "owner").comparison_baseline
        assert anchor.confirmed_in_turn_id == recorded.id
        assert anchor.basis.base_fiscal_year == 2023
        assert anchor.basis.metric == metric
    finally:
        reopened.close()


def test_comparison_scope_is_durable_and_replaced_only_by_explicit_intent(repo):
    from finrag.agent.state import ComparisonBasis, ComparisonPatch

    c = repo.create("owner", "2026-11-18")
    basis = ComparisonBasis(
        ticker="A1",
        metric="Operating income",
        business_scope="Tools",
        base_fiscal_year=2022,
        presentation="restated",
    )
    initial = message("first", 0, comparison_patch=ComparisonPatch(set=basis))
    turn, token = repo.admit(c.id, "owner", initial)
    repo.complete(c.id, "owner", turn.id, token, TurnResult(outcome="answered"))
    assert repo.admit(c.id, "owner", initial)[1] is None
    following, token = repo.admit(c.id, "owner", message("follow", 1, raw_message="Company totals"))
    repo.complete(c.id, "owner", following.id, token, TurnResult(outcome="answered"))

    restarted = ConversationRepository(settings().database_url.get_secret_value(), repo.schema)
    try:
        saved = restarted.get(c.id, "owner").comparison_baseline
        assert saved.basis == basis and saved.confirmed_in_turn_id == turn.id
        replacement = ComparisonPatch(set=basis.model_copy(update={"base_fiscal_year": 2023}))
        failed, token = restarted.admit(
            c.id, "owner", message("failed", 2, comparison_patch=replacement)
        )
        restarted.complete(c.id, "owner", failed.id, token, TurnResult(outcome="cancelled"))
        assert restarted.get(c.id, "owner").comparison_baseline == saved

        changed, token = restarted.admit(
            c.id, "owner", message("change", 3, comparison_patch=replacement)
        )
        restarted.complete(c.id, "owner", changed.id, token, TurnResult(outcome="answered"))
        saved = restarted.get(c.id, "owner").comparison_baseline
        assert saved.basis.base_fiscal_year == 2023 and saved.confirmed_in_turn_id == changed.id

        switched, token = restarted.admit(
            c.id, "owner", message("switch", 4, interaction="topic_switch")
        )
        restarted.complete(
            c.id, "owner", switched.id, token, TurnResult(outcome="insufficient_evidence")
        )
        assert restarted.get(c.id, "owner").comparison_baseline is None
    finally:
        restarted.close()
