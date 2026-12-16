"""Offline disaster recovery exercise. Uses only a new private PostgreSQL cluster."""

import os
import secrets
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from finrag.serving.conversations import ConversationRepository
from finrag.serving.readiness import check_conversation_store

pytestmark = pytest.mark.skipif(
    os.getenv("FINRAG_RECOVERY_INTEGRATION") != "1",
    reason="opt in with local PostgreSQL server and client programs on PATH",
)


@pytest.fixture
def cluster():
    # No TCP listener, inherited PostgreSQL settings or connection to the application DB.
    with tempfile.TemporaryDirectory(prefix="finrag-", dir="/tmp") as tmp:
        home = Path(tmp)
        data = home / "pgdata"
        env = {"PATH": os.environ["PATH"], "HOME": tmp, "LC_ALL": "C"}
        password = secrets.token_hex(24)
        pw = home / "init-password"
        pw.write_text(password + "\n")
        pw.chmod(0o600)

        def run(*argv, client=False):
            subprocess.run(
                argv, env={**env, "PGPASSWORD": password} if client else env,
                stdin=subprocess.DEVNULL, check=True, capture_output=True, timeout=30,
            )

        run("initdb", "-D", data, "-U", "fixture", "-E", "UTF8", "--locale=C",
            "--auth-host=reject", "--auth-local=scram-sha-256", f"--pwfile={pw}")
        pw.unlink()
        run("pg_ctl", "-D", data, "-l", home / "log", "-o", f"-c listen_addresses='' -k {tmp}", "-w", "start")
        try:
            def connect(database):
                return make_conninfo(host=tmp, dbname=database, user="fixture", password=password)

            def restore():
                backup = home / "snapshot"
                flags = ("-w", "-h", tmp, "-U", "fixture")
                run("pg_dump", *flags, "-d", "postgres", "-Fc", "-n", "finrag_conversations",
                    "--no-owner", "--no-privileges", "-f", backup, client=True)
                with psycopg.connect(connect("postgres"), autocommit=True) as db:
                    db.execute("CREATE DATABASE restored")
                run("pg_restore", *flags, "-d", "restored", "--single-transaction",
                    "--no-owner", "--no-privileges", backup, client=True)
                return ConversationRepository(connect("restored"))

            with closing(ConversationRepository(connect("postgres"))) as source:
                assert not source.connection.execute("SHOW listen_addresses").fetchone()["listen_addresses"]
                yield source, restore
        finally:
            run("pg_ctl", "-D", data, "-w", "-m", "fast", "stop")


def test_checkpoint_connection_with_password(cluster):
    repo, _ = cluster
    repo.setup()
    assert check_conversation_store(repo)


def test_backup_restore_and_resume(cluster):
    from test_conversation_repository import message, prepare

    from finrag.agent.conversation import ConversationCoordinator
    from finrag.agent.state import EvidenceRef, PendingClarification, TurnResult
    from finrag.serving.conversation_audit import verify_conversations
    from finrag.serving.conversations import ConversationConflict

    calls = []

    def execute(plan, turn, trace, control):
        calls.append(turn.sequence)
        if turn.sequence == 1:
            return TurnResult(
                outcome="answered", answer="Synthetic answer",
                evidence=[EvidenceRef(
                    id="first", source_turn_id=turn.id, document_id="filing", accession="acc",
                    document_hash="1" * 64, publication_id="test", filed_at="2024-02-01",
                    block_id="block", start=1, end=7, report_fy=2023,
                )],
            )
        if turn.sequence == 2:
            return TurnResult(
                outcome="clarification_required", pending_action="replace",
                pending=PendingClarification(id="pending", originating_turn_id=turn.id, scope_revision=2,
                                             unresolved_fields=["metric"], question="Which metric?"),
            )
        assert turn.sequence == 3 and turn.input.clarification_id == "pending"
        return TurnResult(outcome="answered", evidence=[first.result.evidence[0].model_copy(update={"id": "new"})])

    original, restore = cluster
    original.setup()
    conversation = original.create("owner-a", "2024-02-21")
    other = original.create("owner-b", "2024-02-21")
    c = conversation.id
    coordinator = ConversationCoordinator(original, prepare, execute, enabled=True)
    request = message("comparison", scope_patch={"set": {"report_years": [2023]}},
                      comparison_patch={"set": {"ticker": "SYN", "metric": "revenue",
                                                "business_scope": "consolidated", "base_fiscal_year": 2023,
                                                "presentation": "reported"}})
    first = coordinator.submit(c, "owner-a", request)
    follow_up = message("clarify", 1)
    second = coordinator.submit(c, "owner-a", follow_up)
    assert first.result.answer and second.result.pending
    before = verify_conversations(original)
    assert before["ok"] and before["sessions"] == before["turns"] == 2
    assert not any(value in str(before) for value in ["owner-a", c, first.id, first.result.answer])
    with closing(restore()) as db:
        assert verify_conversations(db, before["state_sha256"])["ok"]
        saved = db.get(c, "owner-a")
        assert saved.pending == second.result.pending and saved.scope_sources["report_years"] == first.id
        assert saved.comparison_baseline.basis.base_fiscal_year == 2023
        assert saved.comparison_baseline.confirmed_in_turn_id == first.id
        with db.checkpointer() as saver:
            state = saver.get({"configurable": {"thread_id": c}})["channel_values"]
            assert state["turn_id"] == second.id
        with pytest.raises(ConversationConflict, match="not_found"):
            db.get(c, "owner-b")
        active = ConversationCoordinator(db, prepare, execute, enabled=True)
        assert active.submit(c, "owner-a", request) == first
        assert active.submit(c, "owner-a", follow_up) == second
        assert calls == [1, 2]
        with pytest.raises(ConversationConflict, match="idempotency"):
            active.submit(c, "owner-a", message("comparison", raw_message="replacement"))
        third = active.submit(c, "owner-a", message("answer", 2, clarification_id="pending"))
        assert calls == [1, 2, 3] and third.result.evidence[0].source_turn_id == first.id
        assert db.get(c, "owner-a").pending is None
        current = verify_conversations(db)
        assert current["ok"] and current["turns"] == 3
        assert not verify_conversations(original, current["state_sha256"])["checks"]["snapshot"]
        orphan, lease = db.admit(other.id, "owner-b", message())
        with pytest.raises(ValueError, match="foreign_evidence"):
            db.complete(other.id, "owner-b", orphan.id, lease, third.result)
        assert verify_conversations(db)["running"] == 1
        db.interrupt(other.id, "owner-b", orphan.id)
        with pytest.raises(ConversationConflict, match="lease_lost"):
            db.complete(other.id, "owner-b", orphan.id, lease, first.result)
        final = verify_conversations(db)
        assert not final["ok"] and final["reconciliation_required"] == 1
        assert final["checks"]["sessions"] and final["checks"]["evidence"]


def test_verify_command_is_read_only_and_honors_pinned_state(cluster, monkeypatch, capsys):
    import json
    import sys
    from types import SimpleNamespace

    from finrag.serving import cli

    original, _ = cluster
    monkeypatch.setattr(cli, "settings", lambda: SimpleNamespace(database_url=original._dsn))
    command = ["finrag", "conversation-db", "--action", "verify"]
    monkeypatch.setattr(sys, "argv", command)
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 1 and not original.inspect()["tables"]
    assert json.loads(capsys.readouterr().out)["checks"] == {"schema": False}
    original.setup()
    private = original.create("user-identity", "2024-02-21")
    cli.main()
    output = capsys.readouterr().out
    checksum = json.loads(output)["state_sha256"]
    assert private.id not in output and private.owner_id not in output
    assert original._dsn.get_secret_value() not in output
    monkeypatch.setattr(sys, "argv", [*command, "--expected-state-sha256", checksum])
    cli.main()
    assert json.loads(capsys.readouterr().out)["checks"]["snapshot"]
    original.create("example", "2025-02-21")
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 1 and not json.loads(capsys.readouterr().out)["checks"]["snapshot"]


def test_crash_before_dump_preserves_hold_without_resubmission(cluster, tmp_path):
    from test_conversation_repository import message, prepare

    from finrag.agent.conversation import ConversationCoordinator
    from finrag.providers.llm import Budget
    from finrag.serving.conversation_audit import verify_conversations
    from finrag.serving.conversations import ConversationConflict

    original, restore = cluster
    original.setup()
    c = original.create("owner", "2024-02-21")
    path = tmp_path / "simulated-ledger.jsonl"
    billing = Budget(path)

    def crash(*_):
        billing.reserve("0.01", "fixture", "simulation")
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        ConversationCoordinator(original, prepare, crash, enabled=True).submit(c.id, "owner", message())
    prior = verify_conversations(original)
    assert not prior["ok"] and prior["running"] == 1
    archived_ledger = path.read_bytes()
    with closing(restore()) as db:
        blocked = verify_conversations(db, prior["state_sha256"])
        assert blocked["checks"]["snapshot"] and not blocked["ok"]
        after = ConversationCoordinator(db, prepare, lambda *_: pytest.fail("duplicate execution"), enabled=True)
        receipt = after.submit(c.id, "owner", message())
        assert receipt.status == "running"
        db.interrupt(c.id, "owner", receipt.id)
        duplicate = after.submit(c.id, "owner", message())
        assert duplicate.status == "interrupted" and duplicate.result.billing_unknown
        with pytest.raises(ConversationConflict, match="billing_reconciliation_required"):
            after.submit(c.id, "owner", message("new", 1))
        assert verify_conversations(db)["reconciliation_required"] == 1
    assert Budget(path).snapshot(read_only=True)["unresolved_reserved_usd"] == "0.01"
    assert archived_ledger == path.read_bytes()
