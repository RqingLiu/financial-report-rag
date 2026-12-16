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


def test_worker_interrupt_preserves_lease_and_unknown_provider_charge(repo, tmp_path):
    ledger = Budget(tmp_path / "fixture-ledger.jsonl")
    c = repo.create("owner", "2024-02-21")

    def execute(p, t, trace, control):
        ledger.reserve(".01", "fixture", "simulated_unknown_billing")
        assert control.headroom_id
        raise KeyboardInterrupt

    co = ConversationCoordinator(repo, prepare, execute, enabled=True)
    with pytest.raises(KeyboardInterrupt):
        co.submit(c.id, "owner", message())
    assert ledger.snapshot()["unresolved_reserved_usd"] == "0.01"
    running, token = repo.admit(c.id, "owner", message())
    assert token is None and running.status == "running"
    receipt = repo.interrupt(c.id, "owner", running.id)
    assert receipt.status == "interrupted" and receipt.result.billing_unknown


def test_commit_failure_keeps_running_receipt_and_never_replays(repo, monkeypatch):
    c = repo.create("owner", "2024-02-21")
    seen = []

    def execute(*args):
        seen.append(1)
        return TurnResult(outcome="answered", answer="fixture")

    co = ConversationCoordinator(repo, prepare, execute, enabled=True)

    def failed_commit(*args):
        raise RuntimeError("injected commit failure")

    monkeypatch.setattr(repo, "complete_with_state", failed_commit)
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


def test_structured_group_and_basis_round_trip_without_splitting_names(repo):
    current = repo.create("owner", "2026-01-01")
    names = ["R&D", "Equipment/Services"]
    label = " + ".join(names)
    question = "Use HORIZON R&D and Equipment/Services FY2024 revenue as originally reported as the baseline."
    record, lease = repo.admit(current.id, "owner", message(raw_message=question))
    fields = {"metric": "revenue", "business_scope": label, "business_members": names}
    repo.complete(current.id, "owner", record.id, lease, TurnResult(
        outcome="answered", answer="Recorded [E1]",
        comparison_definition=dict(ticker="HORIZON", base_fiscal_year=2024, presentation="reported", **fields),
        resolved_intent=dict(question=question, tickers=["HORIZON"], fact_years=[2024], **fields),
    ))
    reopened = ConversationRepository(settings().database_url.get_secret_value(), repo.schema)
    try:
        assert reopened.turn(current.id, "owner", record.id).result.resolved_intent.business_members == names
        assert reopened.get(current.id, "owner").comparison_baseline.basis.business_members == names
    finally:
        reopened.close()


@pytest.mark.parametrize("stop", ["cancelled", "deadline_exceeded", "dependency_failure"])
def test_settled_call_does_not_lock_conversation_after_local_stop(repo, tmp_path, stop):
    ledger = Budget(tmp_path / "local.jsonl")
    c = repo.create("owner", "2024-02-21")
    cancel = Event()
    clock = [0.0]

    def execute(p, t, trace, control):
        request = ledger.reserve(".01", "fixture", "planning")
        ledger.settle(request, ".002", {"total_tokens": 1})
        assert set(control.held) == {control.headroom_id}
        if stop == "cancelled":
            cancel.set()
        elif stop == "deadline_exceeded":
            clock[0] = 1000.0
        else:
            raise RuntimeError("local failure after settlement")
        return TurnResult(outcome="answered")

    co = ConversationCoordinator(repo, prepare, execute, enabled=True)
    turn = co.submit(c.id, "owner", message(), cancelled=cancel.is_set, clock=lambda: clock[0])
    assert turn.result.outcome == stop
    assert Decimal(turn.result.usage["paid_known_usd"]) == Decimal(".002")
    assert Decimal(turn.result.usage["paid_unresolved_usd"]) == 0
    assert Decimal(ledger.snapshot()["unresolved_reserved_usd"]) == 0
    assert not turn.result.billing_unknown
    assert repo.get(c.id, "owner").status == "ready"
    assert co.submit(c.id, "owner", message()).id == turn.id
    next_turn, token = repo.admit(c.id, "owner", message("next", 1))
    assert token and next_turn.sequence == 2


def test_cleanup_failure_retains_policy_hold_and_locks_session(repo, tmp_path, monkeypatch):
    ledger = Budget(tmp_path / "local.jsonl")
    c = repo.create("owner", "2024-02-21")

    def fail_release(_):
        raise OSError("fixture ledger unavailable")

    def execute(p, t, trace, control):
        request = ledger.reserve(".01", "fixture", "planning")
        ledger.settle(request, ".002", {"total_tokens": 1})
        return TurnResult(outcome="answered")

    monkeypatch.setattr(ledger, "release_policy_hold", fail_release)
    co = ConversationCoordinator(repo, prepare, execute, enabled=True)
    result = co.submit(c.id, "owner", message()).result
    assert result.billing_unknown and result.error_code
    assert Decimal(ledger.snapshot()["unresolved_reserved_usd"]) == RunPolicy().answer_headroom_usd
    with pytest.raises(ConversationConflict, match="billing_reconciliation_required"):
        repo.admit(c.id, "owner", message("next", 1))


@pytest.mark.parametrize("unknown", ["provider", "ledger"])
def test_unknown_charge_blocks_follow_up_even_with_a_returned_result(repo, tmp_path, unknown):
    ledger = Budget(tmp_path / "local.jsonl")
    c = repo.create("owner", "2024-02-21")

    def execute(p, t, trace, control):
        if unknown == "ledger":
            ledger.reserve(".01", "fixture", "unsettled")
        return TurnResult(outcome="dependency_failure", billing_unknown=unknown == "provider")

    co = ConversationCoordinator(repo, prepare, execute, enabled=True)
    assert co.submit(c.id, "owner", message()).result.billing_unknown
    with pytest.raises(ConversationConflict, match="billing_reconciliation_required"):
        repo.admit(c.id, "owner", message("next", 1))


def test_abrupt_worker_exit_keeps_attributable_holds_without_paid_replay(repo, tmp_path):
    from finrag.core.files import read_jsonl

    c = repo.create("owner", "2024-02-21")
    path = tmp_path / "interrupted.jsonl"
    script = """
import os, runpy, sys
from pathlib import Path
fixture = runpy.run_path(sys.argv[1])
r = fixture["ConversationRepository"](fixture["settings"]().database_url.get_secret_value(), sys.argv[2])
ledger = fixture["Budget"](Path(sys.argv[4]))
def crash(p, turn, trace, control):
    ledger.reserve(".01", "fixture", "simulated_dispatch")
    os._exit(74)
co = fixture["ConversationCoordinator"](r, fixture["prepare"], crash, enabled=True)
co.submit(sys.argv[3], "owner", fixture["message"]())
"""
    process = subprocess.run(
        [os.sys.executable, "-c", script, __file__, repo.schema, c.id, str(path)],
        check=False,
        capture_output=True,
        timeout=15,
    )
    assert process.returncode == 74
    running, token = repo.admit(c.id, "owner", message())
    assert token is None and running.status == "running"
    holds = read_jsonl(path)
    assert {x["provider"] for x in holds} == {"policy", "fixture"}
    assert all(x["event"] == "reserve" and x["run_id"] == running.id for x in holds)
    with pytest.raises(ConversationConflict, match="in_progress"):
        repo.admit(c.id, "owner", message("other"))
    lease = repo.connection.execute(
        "SELECT lease_token FROM conversation_turns WHERE id=%s", (running.id,)
    ).fetchone()["lease_token"]
    stopped = repo.interrupt(c.id, "owner", running.id)
    assert stopped.status == "interrupted" and stopped.result.billing_unknown
    with pytest.raises(ConversationConflict, match="turn_lease_lost"):
        repo.complete(c.id, "owner", running.id, lease, TurnResult(outcome="answered"))
    assert repo.admit(c.id, "owner", message()) == (stopped, None)
    with pytest.raises(ConversationConflict, match="billing_reconciliation_required"):
        repo.admit(c.id, "owner", message("next", 1))
    assert read_jsonl(path) == holds


def test_verified_order_roundtrip_is_owner_private(repo):
    session = repo.create("owner", "2025-09-10")
    row, token = repo.admit(session.id, "owner", message())
    result = TurnResult(
        outcome="answered", answer="Comparison", route="financial_tools",
        peer_order={
            "metric": "net_income",
            "higher": {"ticker": "AA", "year": 2024, "document_id": "first", "document_hash": "a" * 64},
            "lower": {"ticker": "BB", "year": 2024, "document_id": "second", "document_hash": "b" * 64},
        },
    )
    repo.complete(session.id, "owner", row.id, token, result)
    other = ConversationRepository(settings().database_url.get_secret_value(), repo.schema)
    try:
        assert other.history(session.id, "owner")[0].result.peer_order == result.peer_order
        with pytest.raises(ConversationConflict, match="not_found"):
            other.history(session.id, "foreign")
    finally:
        other.close()


@pytest.mark.parametrize("operation", [
    "cancelled", "interrupt", "budget_exhausted", "dependency_failure",
    "invalid_result", "deadline_exceeded", "error_with_answer",
])
def test_abandoned_topic_change_preserves_scope_and_pending_across_restart(repo, operation):
    from finrag.agent.conversation_planning import build_planning_context
    from finrag.agent.state import PendingClarification

    original = repo.create("owner", "2026-01-01")
    anchor, token = repo.admit(original.id, "owner", message(
        "opening", scope_patch=ScopePatch(set={"report_years": [2023]}),
    ))
    pending = PendingClarification(
        id="pending", originating_turn_id=anchor.id, scope_revision=1,
        unresolved_fields=["ticker"], question="Which company?",
    )
    repo.complete(original.id, "owner", anchor.id, token, TurnResult(
        outcome="clarification_required", pending=pending, pending_action="replace",
    ))
    request = message("abandoned", 1, raw_message="Change the topic and use another year.",
                      scope_patch=ScopePatch(set={"report_years": [2025]}), interaction="topic_switch")
    abandoned, token = repo.admit(original.id, "owner", request)
    if operation == "interrupt":
        repo.interrupt(original.id, "owner", abandoned.id, billing_unknown=False)
    else:
        repo.complete(original.id, "owner", abandoned.id, token, TurnResult(
            outcome="answered" if operation == "error_with_answer" else operation,
            error_code="execution_failure" if operation == "error_with_answer" else None,
        ))

    restarted = ConversationRepository(settings().database_url.get_secret_value(), repo.schema)
    try:
        saved = restarted.get(original.id, "owner")
        assert saved.revision == 2 and saved.active_turn_id is None
        assert saved.scope.report_years == [2023]
        assert saved.scope_sources == {"report_years": anchor.id}
        assert saved.pending == pending.model_copy(update={"scope_revision": 2})
        assert restarted.admit(original.id, "owner", request)[1] is None
        audit = restarted.history(original.id, "owner")
        assert [t.id for t in audit] == [anchor.id, abandoned.id]
        recent = restarted.recent_history(original.id, "owner", before=3, limit=1)
        assert [t.id for t in recent] == [anchor.id]
        next_turn, lease = restarted.admit(original.id, "owner", message(
            "confirmation", 2, raw_message="Use the previous year.", clarification_id=pending.id,
        ))
        for history in (audit, recent):
            context = build_planning_context(saved, next_turn, history)
            assert [u.turn_id for u in context.recent_users] == [anchor.id]
            assert context.pending_clarification.id == pending.id
        restarted.complete(original.id, "owner", next_turn.id, lease, TurnResult(outcome="answered"))
        assert restarted.get(original.id, "owner").pending is None
    finally:
        restarted.close()


def test_trace_state_is_the_committed_revision_despite_next_turn(repo, monkeypatch):
    from contextlib import contextmanager

    c = repo.create("owner", "2024-02-21")
    traces = {}
    transaction = repo.connection.transaction

    @contextmanager
    def interleave(*args, **kwargs):
        with transaction(*args, **kwargs) as tx:
            yield tx
        if repo.get(c.id, "owner").revision == 1:
            other = ConversationRepository(settings().database_url.get_secret_value(), repo.schema)
            try:
                next_turn, token = other.admit(c.id, "owner", message(
                    "next", 1, scope_patch=ScopePatch(set={"report_years": [2025]}),
                ))
                other.complete(c.id, "owner", next_turn.id, token, TurnResult(outcome="answered"))
            finally:
                other.close()

    monkeypatch.setattr(repo.connection, "transaction", interleave)
    coordinator = ConversationCoordinator(
        repo, prepare, lambda *args: TurnResult(outcome="answered", answer="first"),
        enabled=True, trace_sink=traces.__setitem__,
    )
    first = coordinator.submit(c.id, "owner", message(scope_patch=ScopePatch(set={"report_years": [2023]})))
    assert repo.get(c.id, "owner").revision == 2
    commit = next(s for s in traces[first.id]["stages"] if s["name"] == "conversation_commit")
    saved = commit["outputs"]["state_after"]
    assert saved["revision"] == first.sequence == 1
    assert saved["scope"]["report_years"] == [2023]
    assert saved["active_turn_id"] is None and "owner_id" not in saved


def test_failed_origin_cannot_supply_another_answer(repo):
    c = repo.create("owner", "2024-02-21")
    failed, lease = repo.admit(c.id, "owner", message())
    result = TurnResult(outcome="invalid_result", evidence=[{
        "id": "ref", "source_turn_id": failed.id, "document_id": "d", "accession": "a",
        "document_hash": "a" * 64, "publication_id": "p", "filed_at": "2024-02-21",
        "block_id": "b", "start": 0, "end": 2, "report_fy": 2024,
    }])
    repo.complete(c.id, "owner", failed.id, lease, result)
    assert repo.turn(c.id, "owner", failed.id).result.evidence == result.evidence
    current, token = repo.admit(c.id, "owner", message("next", 1))
    with pytest.raises(ValueError, match="foreign_evidence"):
        repo.complete(c.id, "owner", current.id, token, TurnResult(
            outcome="answered", evidence=result.evidence,
        ))
    assert repo.get(c.id, "owner").revision == 1
    repo.complete(c.id, "owner", current.id, token, TurnResult(outcome="insufficient_evidence"))
    recent = repo.recent_history(c.id, "owner", before=3)
    assert [r.id for r in recent] == [failed.id, current.id]
    assert not recent[0].can_update_context and recent[1].can_update_context
    assert not recent[0].result.evidence and recent[0].input == failed.input
    assert repo.history(c.id, "owner")[0].result.evidence == result.evidence


@pytest.mark.parametrize("edit", [
    {"scope_patch": ScopePatch(clear=["ticker"])},
    {"scope_patch": ScopePatch(set={"report_years": [2022]})},
    {"comparison_patch": {"clear": True}},
    {"interaction": "topic_switch"},
])
def test_failed_edit_has_same_visibility_in_memory_and_database(repo, edit):
    c = repo.create("owner", "2026-01-01")
    for seq, patch in enumerate(({}, edit)):
        turn, lease = repo.admit(c.id, "owner", message(str(seq), seq, **patch))
        repo.complete(c.id, "owner", turn.id, lease, TurnResult(
            outcome="dependency_failure", answer="unverified text", report_document_ids=["stale"],
            resolved_intent={"question": "Unverified", "tickers": ["FICTION"]},
        ))
    audit = repo.history(c.id, "owner")
    assert [t.eligible_for_context for t in audit] == [True, False]
    recent = repo.recent_history(c.id, "owner", before=3, limit=1)
    assert recent == [audit[0].context_view()]
    assert recent[0].input.raw_message == audit[0].input.raw_message
    assert not recent[0].result.report_document_ids and not recent[0].result.resolved_intent
    assert not recent[0].result.answer
    assert not repo.get(c.id, "owner").scope_sources


def test_one_provenance_lookup_for_multiple_origins_and_full_evidence_limit(repo, monkeypatch):
    c = repo.create("owner", "2026-01-01")
    reused = []
    for i in range(2):
        origin, lease = repo.admit(c.id, "owner", message(f"source{i}", i))
        result = TurnResult(outcome="answered", evidence=[{
            "id": f"ref{j}", "source_turn_id": origin.id, "document_id": f"doc{i}",
            "accession": "a", "document_hash": "b" * 64, "publication_id": "p",
            "filed_at": "2024-01-01", "block_id": f"block{j}", "start": j, "end": j + 2,
            "report_fy": 2023,
        } for j in range(50)])
        repo.complete(c.id, "owner", origin.id, lease, result)
        reused.extend(e.model_copy(update={
            "id": f"fresh-{i}-{e.id}", "validation_version": "new",
        }) for e in result.evidence)
    current, lease = repo.admit(c.id, "owner", message("reuse", 2))
    execute = repo.connection.execute
    lookups = []

    def instrument(query, *args, **kwargs):
        text = query if isinstance(query, str) else query.as_string(repo.connection)
        if "conversation_evidence" in text and "SELECT" in text:
            lookups.append(1)
        return execute(query, *args, **kwargs)

    monkeypatch.setattr(repo.connection, "execute", instrument)
    invalid = [*reused[:-1], reused[-1].model_copy(update={"end": 500})]
    with pytest.raises(ValueError, match="foreign_evidence_turn"):
        repo.complete(c.id, "owner", current.id, lease, TurnResult(outcome="answered", evidence=invalid))
    assert repo.get(c.id, "owner").revision == 2
    failed = len(lookups)
    lookups.clear()
    repo.complete(c.id, "owner", current.id, lease, TurnResult(outcome="answered", evidence=reused))
    assert repo.turn(c.id, "owner", current.id).result.evidence == reused
    assert (failed, len(lookups)) == (1, 1)


def test_plain_failed_question_cannot_clear_pending_state(repo):
    from finrag.agent.state import PendingClarification

    c = repo.create("owner", "2026-01-01")
    anchor, token = repo.admit(c.id, "owner", message())
    pending = PendingClarification(
        id="choice", originating_turn_id=anchor.id, scope_revision=1,
        unresolved_fields=["ticker"], question="Which issuer?",
    )
    repo.complete(c.id, "owner", anchor.id, token, TurnResult(
        outcome="clarification_required", pending=pending, pending_action="replace",
    ))
    turn, token = repo.admit(c.id, "owner", message("failed", 1))
    repo.complete(c.id, "owner", turn.id, token, TurnResult(
        outcome="dependency_failure", error_code="unavailable", pending_action="clear",
    ))
    assert repo.get(c.id, "owner").pending == pending.model_copy(update={"scope_revision": 2})


@pytest.mark.parametrize("fault", [
    "owner", "revision", "turn", "client_key", "request", "origin", "missing_evidence",
    "foreign_origin", "answer", "other_session",
])
def test_verify_restored_session_rejects_corruption_without_disclosing_content(repo, fault):
    from finrag.serving.conversation_audit import verify_conversations

    c = repo.create("owner", "2025-10-31")
    earlier = repo.create("second-owner", "2025-10-31")
    first, lease = repo.admit(c.id, "owner", message(
        raw_message="synthetic private input", scope_patch=ScopePatch(set={"report_years": [2024]}),
    ))
    repo.complete(c.id, "owner", first.id, lease, TurnResult(
        outcome="answered", answer="synthetic private response",
        evidence=[{
            "id": "source", "source_turn_id": first.id, "document_id": "report", "accession": "test",
            "document_hash": "a" * 64, "publication_id": "fixture", "filed_at": "2025-01-02",
            "block_id": "block", "start": 0, "end": 20, "report_fy": 2024,
        }],
    ))
    initial = verify_conversations(repo)
    assert initial["ok"] and initial["turns"] == 1
    db = repo.connection
    if fault == "owner":
        db.execute("UPDATE conversations SET owner_id='different' WHERE id=%s", (c.id,))
    elif fault == "revision":
        db.execute("UPDATE conversations SET revision=2 WHERE id=%s", (c.id,))
    elif fault == "turn":
        db.execute("UPDATE conversation_turns SET conversation_id=%s", (earlier.id,))
    elif fault == "client_key":
        db.execute("UPDATE conversation_turns SET client_key='changed'")
    elif fault == "request":
        db.execute("""UPDATE conversation_turns SET data=jsonb_set(data,'{input,raw_message}','"changed"')""")
    elif fault == "origin":
        db.execute("""UPDATE conversations SET data=jsonb_set(
            data,'{scope_sources,report_years}','"other"') WHERE id=%s""", (c.id,))
    elif fault == "missing_evidence":
        db.execute("DELETE FROM conversation_evidence")
    elif fault == "foreign_origin":
        # Change the receipt AND its mirror. Neither can vouch for a missing source.
        db.execute("""UPDATE conversation_turns SET data=jsonb_set(
            data,'{result,evidence,0,source_turn_id}','"other"')""")
        db.execute("""UPDATE conversation_evidence SET data=jsonb_set(data,'{source_turn_id}','"other"')""")
    elif fault == "answer":
        db.execute("""UPDATE conversation_turns SET data=jsonb_set(data,'{result,answer}','"changed"')""")
    elif fault == "other_session":
        db.execute("DELETE FROM conversations WHERE id=%s", (earlier.id,))
    baseline = verify_conversations(repo)
    assert baseline["ok"] == (fault in {"answer", "other_session"})
    result = verify_conversations(repo, initial["state_sha256"])
    assert not result["ok"] and not result["checks"]["snapshot"]
    assert result == verify_conversations(repo, initial["state_sha256"])
    assert not any(text in str(result) for text in ("owner", "private", first.id, c.id, lease))
