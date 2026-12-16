"""Operator-only recovery check. Read receipts without invoking workers or checkpoints."""

import hashlib
import json

from psycopg import sql

from finrag.agent.state import Conversation, ConversationTurn
from finrag.serving.conversations import (
    _CONTEXT_TURN,
    _CONTEXT_VALUES,
    apply_terminal_state,
    input_digest,
)
from finrag.serving.readiness import check_conversation_store


def evidence_matches(db):
    """Require a one-to-one mirror of receipts and an eligible same-session origin."""
    row = db.execute(sql.SQL("""
        WITH expected AS (
            SELECT t.conversation_id, t.id AS turn_id, ref->>'id' AS id, ref AS data
            FROM conversation_turns t
            CROSS JOIN LATERAL jsonb_array_elements(t.data #> '{{result,evidence}}') AS x(ref)
        )
        SELECT NOT EXISTS (
            SELECT * FROM expected EXCEPT ALL SELECT conversation_id,turn_id,id,data FROM conversation_evidence
        ) AND NOT EXISTS (
            SELECT conversation_id,turn_id,id,data FROM conversation_evidence EXCEPT ALL SELECT * FROM expected
        ) AND NOT EXISTS (
            SELECT 1 FROM conversation_evidence r
            JOIN conversation_turns dest ON dest.id=r.turn_id
            WHERE r.data->>'source_turn_id' <> r.turn_id AND NOT EXISTS (
                SELECT 1 FROM conversation_evidence e
                JOIN conversation_turns t ON t.id=e.turn_id AND t.conversation_id=e.conversation_id
                WHERE e.conversation_id=r.conversation_id AND e.turn_id=r.data->>'source_turn_id'
                    AND t.sequence<dest.sequence AND {}
                    AND (e.data - 'id' - 'validation_version')=(r.data - 'id' - 'validation_version')
            )
        ) AS ok
    """).format(_CONTEXT_TURN), (_CONTEXT_VALUES,)).fetchone()
    return row["ok"]


def replay_session(saved, turns):
    """Derive the committed state from typed receipts in sequence, without answer generation."""
    expected = Conversation(id=saved.id, owner_id=saved.owner_id, created_at=saved.created_at,
                            default_as_of=saved.default_as_of)
    for row in turns:
        t = ConversationTurn.model_validate(row["data"])
        if (
            expected.active_turn_id or expected.status != "ready"
            or t.conversation_id != expected.id or t.id != row["id"]
            or t.sequence != row["sequence"] or t.sequence != expected.revision + 1
            or t.input.expected_revision != expected.revision or t.status != row["status"]
            or t.input.client_key != row["client_key"] or input_digest(t.input) != row["payload_hash"]
            or (t.input.clarification_id and (
                not expected.pending or expected.pending.id != t.input.clarification_id
            ))
        ):
            return False
        if t.status == "running":
            if t.result or t.ended_at:
                return False
            expected.active_turn_id = t.id
        else:
            if not t.result or not t.ended_at:
                return False
            apply_terminal_state(expected, t)
    return expected == saved


def verify_conversations(repo, expected_sha256=None):
    """Audit a quiesced database. A matching snapshot alone cannot authorize billing."""
    db = repo.connection
    digest = hashlib.sha256()
    checks = {}
    counts = dict.fromkeys(("sessions", "turns", "running", "reconciliation_required"), 0)

    def record(data, label):
        counts[label] += 1
        digest.update(json.dumps([label, data], sort_keys=True).encode() + b"\n")

    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        checks["schema"] = check_conversation_store(repo)
        if not checks["schema"]:
            return {"ok": False, "checks": checks}
        checks["evidence"] = evidence_matches(db)
        checks["sessions"] = True
        with db.cursor(name="audit_sessions") as sessions, db.cursor(name="audit_turns") as turns:
            sessions.itersize = turns.itersize = 32
            sessions.execute('SELECT * FROM conversations ORDER BY id COLLATE "C"')
            turns.execute('SELECT id,conversation_id,sequence,status,client_key,payload_hash,data '
                          'FROM conversation_turns ORDER BY conversation_id COLLATE "C",sequence')
            current = next(turns, None)

            def receipts(session_id):
                nonlocal current
                while current and current["conversation_id"] == session_id:
                    item, current = current, next(turns, None)
                    record(item, "turns")
                    yield item

            for row in sessions:
                record(row, "sessions")
                counts["running"] += int(row["active_turn_id"] is not None)
                try:
                    saved = Conversation.model_validate(row["data"])
                    counts["reconciliation_required"] += int(saved.status == "reconciliation_required")
                    identity = (saved.id, saved.owner_id, saved.revision, saved.active_turn_id)
                    stored = (row["id"], row["owner_id"], row["revision"], row["active_turn_id"])
                    if identity != stored or not replay_session(saved, receipts(row["id"])):
                        checks["sessions"] = False
                        break
                except ValueError:
                    checks["sessions"] = False
                    break
            checks["sessions"] &= current is None
        if not checks["sessions"]:
            # A partial scan cannot report complete counts or establish quiescence.
            counts.clear()
            checks["quiescent"] = False
        else:
            checks["quiescent"] = not counts["running"] and not counts["reconciliation_required"]
        checksum = digest.hexdigest() if checks["sessions"] and checks["evidence"] else None
        if expected_sha256 is not None:
            checks["snapshot"] = checksum == expected_sha256
    return {"ok": all(checks.values()), "checks": checks, "state_sha256": checksum, **counts}
