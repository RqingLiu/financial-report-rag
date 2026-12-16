"""Explicit application persistence. No source-index DDL, clients or paid replay."""

import hashlib
import json
import re
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from finrag.agent.comparison_memory import comparison_after_turn
from finrag.agent.conversation_layers import apply_baseline_mutation
from finrag.agent.state import (
    CONTEXT_OUTCOMES,
    Conversation,
    ConversationTurn,
    TurnInput,
    TurnResult,
)

SCHEMA_VERSION = "finrag.conversations:1"
APP_TABLES = ("conversations", "conversation_turns", "conversation_evidence")


# Mirror ConversationTurn.can_update_context, including setup-only messages.
_CONTEXT_TURN = sql.SQL("""
    t.status='completed' AND (
        t.data->>'result' IS NULL OR (
            t.data #>> '{result,outcome}' = ANY(%s)
            AND COALESCE(t.data #>> '{result,error_code}', '') = ''
        )
    )
""")
_CONTEXT_VALUES = [str(value) for value in CONTEXT_OUTCOMES]
# Keep ordinary questions for follow-up intent only. Never use this wider
# predicate when validating a financial evidence origin.
_VISIBLE_MESSAGE = _CONTEXT_TURN + sql.SQL("""
    OR (t.status='completed' AND t.data #>> '{result,outcome}' <> 'cancelled'
        AND t.data #>> '{input,interaction}' = 'message'
        AND t.data #>> '{input,clarification_id}' IS NULL
        AND t.data #>> '{input,comparison_patch}' IS NULL
        AND t.data #> '{input,scope_patch,set}' = '{}'::jsonb
        AND t.data #> '{input,scope_patch,clear}' = '[]'::jsonb)
""")


class ConversationConflict(RuntimeError):
    """Stable error codes only; SQL/credentials are not part of a public error."""


def namespace(value):
    if not re.fullmatch(r"finrag_conversations(?:_live|_t[a-f0-9]{32})?", value):
        raise ValueError("invalid_conversation_namespace")
    return value


def now():
    return datetime.now(UTC).isoformat()


def input_digest(message: TurnInput):
    return hashlib.sha256(
        json.dumps(
            message.model_dump(
                mode="json",
                exclude={"comparison_patch"} if message.comparison_patch is None else None,
            ),
            sort_keys=True,
        ).encode()
    ).hexdigest()


def apply_terminal_state(c: Conversation, turn: ConversationTurn):
    """Apply a committed receipt without executing a worker or opening a connection."""
    result = turn.result
    if result.pending_action == "replace":
        if (
            result.pending is None
            or result.outcome != "clarification_required"
            or result.pending.originating_turn_id != turn.id
            or result.pending.scope_revision != c.revision + 1
        ):
            raise ValueError("invalid_pending_clarification")
    elif result.pending is not None:
        raise ValueError("invalid_pending_action")
    # An abandoned request still consumes its revision and retains billing evidence.
    if turn.can_update_context:
        patch = turn.input.scope_patch
        if turn.input.interaction == "topic_switch" or patch.clear or patch.set.model_fields_set:
            c.peer_turn_id = None
        if (result.peer_order and result.route == "financial_tools"
                and result.outcome == "answered" and not result.error_code):
            c.peer_turn_id = turn.id
        c.baseline_registry = apply_baseline_mutation(c, turn, result)
        c.comparison_baseline = comparison_after_turn(c.comparison_baseline, turn, result)
        c.scope = turn.input.scope_patch.apply(c.scope)
        for key in [*turn.input.scope_patch.clear, *turn.input.scope_patch.set.model_fields_set]:
            c.scope_sources[key] = turn.id
        if result.pending_action == "replace":
            c.pending = result.pending
        elif (
            result.pending_action == "clear"
            or turn.input.interaction == "topic_switch"
            or (
                turn.input.clarification_id
                and not result.error_code
                and result.outcome != "clarification_required"
            )
        ):
            c.pending = None
    c.revision += 1
    if c.pending:
        c.pending = c.pending.model_copy(update={"scope_revision": c.revision})
    c.active_turn_id = None
    if result.billing_unknown:
        c.status = "reconciliation_required"


class ConversationRepository:
    def __init__(self, dsn, schema="finrag_conversations"):
        self.schema = namespace(schema)
        # Connection.info.dsn deliberately omits credentials needed by a new saver.
        self._dsn = SecretStr(dsn)
        self.connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row, connect_timeout=5)
        try:
            # Missing application tables must never fall back to source tables.
            self.connection.execute("SET statement_timeout TO '5s'")
            self.connection.execute("SET lock_timeout TO '3s'")
            self.connection.execute(
                sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(self.schema))
            )
        except BaseException:
            self.connection.close()
            raise

    def close(self):
        self.connection.close()

    def setup(self, *, dry_run=False):
        """Explicit, resumable schema v1 setup; never called by constructors/startup."""
        plan = {
            "schema": self.schema,
            "version": SCHEMA_VERSION,
            "tables": list(APP_TABLES),
            "checkpointer": "postgres-3.2.1",
        }
        if dry_run:
            return plan
        with self.connection.transaction():
            self.connection.execute(
                sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(self.schema))
            )
            comment = self.connection.execute(
                "SELECT obj_description(oid, 'pg_namespace') AS version FROM pg_namespace "
                "WHERE nspname=%s",
                (self.schema,),
            ).fetchone()["version"]
            if comment not in (None, SCHEMA_VERSION):
                raise ConversationConflict("unsupported_schema_version")
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS conversations ("
                "id text PRIMARY KEY, owner_id text NOT NULL, revision bigint NOT NULL, "
                "active_turn_id text, data jsonb NOT NULL)"
            )
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS conversation_turns ("
                "id text PRIMARY KEY, conversation_id text NOT NULL REFERENCES conversations(id), "
                "sequence bigint NOT NULL, client_key text NOT NULL, payload_hash text NOT NULL, "
                "lease_token text NOT NULL, status text NOT NULL, data jsonb NOT NULL, "
                "UNIQUE(conversation_id,client_key), UNIQUE(conversation_id,sequence))"
            )
            self.connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS one_running_turn ON conversation_turns "
                "(conversation_id) WHERE status='running'"
            )
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS conversation_evidence ("
                "conversation_id text NOT NULL REFERENCES conversations(id), "
                "turn_id text NOT NULL REFERENCES conversation_turns(id), "
                "id text NOT NULL, data jsonb NOT NULL, PRIMARY KEY(turn_id,id))"
            )
            self.connection.execute(
                sql.SQL("COMMENT ON SCHEMA {} IS {}").format(
                    sql.Identifier(self.schema), sql.Literal(SCHEMA_VERSION)
                )
            )
        with self.checkpointer() as saver:
            saver.setup()
        return self.inspect()

    def inspect(self):
        tables = self.connection.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname=%s ORDER BY tablename",
            (self.schema,),
        ).fetchall()
        version = self.connection.execute(
            "SELECT obj_description(oid, 'pg_namespace') AS version FROM pg_namespace "
            "WHERE nspname=%s",
            (self.schema,),
        ).fetchone()
        names = [t["tablename"] for t in tables]
        checkpoint_version = None
        if "checkpoint_migrations" in names:
            checkpoint_version = self.connection.execute(
                "SELECT max(v) AS version FROM checkpoint_migrations"
            ).fetchone()["version"]
        return {
            "schema": self.schema,
            "version": version["version"] if version else None,
            "tables": names,
            "checkpoint_version": checkpoint_version,
        }

    @contextmanager
    def checkpointer(self):
        from langgraph.checkpoint.postgres import PostgresSaver
        from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

        # A dedicated connection is required: checkpointer uses background writes.
        with psycopg.connect(
            self._dsn.get_secret_value(), autocommit=True, row_factory=dict_row, connect_timeout=5
        ) as conn:
            conn.execute(
                sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(self.schema))
            )
            conn.execute("SET statement_timeout TO '5s'")
            yield PostgresSaver(conn, serde=JsonPlusSerializer(allowed_msgpack_modules=[]))

    def create(self, owner_id, as_of):
        c = Conversation(id=uuid4().hex, owner_id=owner_id, created_at=now(), default_as_of=as_of)
        self.connection.execute(
            "INSERT INTO conversations VALUES (%s,%s,0,NULL,%s)",
            (c.id, c.owner_id, Jsonb(c.model_dump(mode="json"))),
        )
        return c

    def _row(self, conversation_id, owner_id, *, lock=False):
        row = self.connection.execute(
            "SELECT * FROM conversations WHERE id=%s AND owner_id=%s"
            + (" FOR UPDATE" if lock else ""),
            (conversation_id, owner_id),
        ).fetchone()
        if row is None:
            raise ConversationConflict("conversation_not_found")
        return row

    def get(self, conversation_id, owner_id):
        return Conversation.model_validate(self._row(conversation_id, owner_id)["data"])

    def list(self, owner_id, *, limit=30):
        if not 1 <= limit <= 100:
            raise ValueError("invalid_history_page")
        rows = self.connection.execute(
            "SELECT data FROM conversations WHERE owner_id=%s ORDER BY data->>'created_at' DESC, id DESC LIMIT %s",
            (owner_id, limit),
        ).fetchall()
        return [Conversation.model_validate(r["data"]) for r in rows]

    def history(self, conversation_id, owner_id, *, after=0, limit=50):
        self._row(conversation_id, owner_id)
        if after < 0 or not 1 <= limit <= 100:
            raise ValueError("invalid_history_page")
        rows = self.connection.execute(
            "SELECT data FROM conversation_turns WHERE conversation_id=%s AND sequence>%s "
            "ORDER BY sequence LIMIT %s",
            (conversation_id, after, limit),
        ).fetchall()
        return [ConversationTurn.model_validate(row["data"]) for row in rows]

    def turn(self, conversation_id, owner_id, turn_id):
        self._row(conversation_id, owner_id)
        row = self.connection.execute(
            "SELECT data FROM conversation_turns WHERE conversation_id=%s AND id=%s",
            (conversation_id, turn_id),
        ).fetchone()
        if row is None:
            raise ConversationConflict("turn_not_found")
        return ConversationTurn.model_validate(row["data"])

    def recent_history(self, conversation_id, owner_id, *, before, limit=2):
        self._row(conversation_id, owner_id)
        if before < 1 or not 1 <= limit <= 100:
            raise ValueError("invalid_history_page")
        rows = self.connection.execute(
            sql.SQL("SELECT t.data FROM conversation_turns t WHERE t.conversation_id=%s "
                    "AND t.sequence<%s AND ({}) ORDER BY t.sequence DESC LIMIT %s").format(_VISIBLE_MESSAGE),
            (conversation_id, before, _CONTEXT_VALUES, limit),
        ).fetchall()
        return [ConversationTurn.model_validate(row["data"]).context_view() for row in reversed(rows)]

    def admit(self, conversation_id, owner_id, message: TurnInput):
        """Return (turn, private execution token or None). No transaction spans execution."""
        fingerprint = input_digest(message)
        with self.connection.transaction():
            row = self._row(conversation_id, owner_id, lock=True)
            prior = self.connection.execute(
                "SELECT * FROM conversation_turns WHERE conversation_id=%s AND client_key=%s",
                (conversation_id, message.client_key),
            ).fetchone()
            if prior:
                if prior["payload_hash"] != fingerprint:
                    raise ConversationConflict("idempotency_payload_mismatch")
                return ConversationTurn.model_validate(prior["data"]), None
            c = Conversation.model_validate(row["data"])
            if c.status != "ready":
                raise ConversationConflict("billing_reconciliation_required")
            if c.revision != message.expected_revision:
                raise ConversationConflict("stale_conversation_revision")
            if message.clarification_id and (
                c.pending is None
                or c.pending.id != message.clarification_id
                or c.pending.scope_revision != c.revision
            ):
                raise ConversationConflict("stale_clarification")
            if row["active_turn_id"]:
                raise ConversationConflict("conversation_turn_in_progress")
            token = uuid4().hex
            turn = ConversationTurn(
                id=uuid4().hex,
                conversation_id=c.id,
                sequence=c.revision + 1,
                input=message,
                started_at=now(),
            )
            self.connection.execute(
                "INSERT INTO conversation_turns VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    turn.id,
                    c.id,
                    turn.sequence,
                    message.client_key,
                    fingerprint,
                    token,
                    turn.status,
                    Jsonb(turn.model_dump(mode="json")),
                ),
            )
            c.active_turn_id = turn.id
            self._save(c)
            return turn, token

    def _save(self, c):
        self.connection.execute(
            "UPDATE conversations SET revision=%s,active_turn_id=%s,data=%s WHERE id=%s",
            (c.revision, c.active_turn_id, Jsonb(c.model_dump(mode="json")), c.id),
        )

    def complete(self, conversation_id, owner_id, turn_id, token, result: TurnResult, *, interrupted=False):
        turn, _ = self.complete_with_state(
            conversation_id, owner_id, turn_id, token, result, interrupted=interrupted
        )
        return turn

    def complete_with_state(
        self, conversation_id, owner_id, turn_id, token, result: TurnResult, *, interrupted=False
    ) -> tuple[ConversationTurn, Conversation]:
        """Return the state written under the same row lock, after commit succeeds."""
        with self.connection.transaction():
            row = self._row(conversation_id, owner_id, lock=True)
            c = Conversation.model_validate(row["data"])
            record = self.connection.execute(
                "SELECT * FROM conversation_turns WHERE conversation_id=%s AND id=%s",
                (conversation_id, turn_id),
            ).fetchone()
            if (
                record is None
                or record["lease_token"] != token
                or record["status"] != "running"
                or c.active_turn_id != turn_id
            ):
                raise ConversationConflict("turn_lease_lost")
            turn = ConversationTurn.model_validate(record["data"])
            if c.revision != turn.input.expected_revision:
                raise ConversationConflict("stale_conversation_revision")
            evidence = [ref.model_dump(mode="json") for ref in result.evidence]
            reused = [ref for ref in evidence if ref["source_turn_id"] != turn.id]
            if reused:
                # Only the local citation handle and revalidation version may change.
                missing = self.connection.execute(
                    sql.SQL("""
                        SELECT 1 FROM jsonb_array_elements(%s) AS requested(ref)
                        WHERE NOT EXISTS (
                            SELECT 1 FROM conversation_evidence e
                            JOIN conversation_turns t ON t.id=e.turn_id
                                AND t.conversation_id=e.conversation_id
                            WHERE e.conversation_id=%s AND e.turn_id=ref->>'source_turn_id'
                                AND t.sequence<%s AND {}
                                AND (e.data - 'id' - 'validation_version')
                                    = (ref - 'id' - 'validation_version')
                        ) LIMIT 1
                    """).format(_CONTEXT_TURN),
                    (Jsonb(reused), c.id, turn.sequence, _CONTEXT_VALUES),
                ).fetchone()
                if missing:
                    raise ValueError("foreign_evidence_turn")
            turn.result, turn.ended_at = result, now()
            turn.status = "interrupted" if interrupted else "completed"
            apply_terminal_state(c, turn)
            self.connection.execute(
                "UPDATE conversation_turns SET status=%s,data=%s WHERE id=%s",
                (turn.status, Jsonb(turn.model_dump(mode="json")), turn.id),
            )
            if evidence:
                with self.connection.cursor() as cursor:
                    cursor.executemany(
                        "INSERT INTO conversation_evidence VALUES (%s,%s,%s,%s)",
                        [(c.id, turn.id, ref["id"], Jsonb(ref)) for ref in evidence],
                    )
            self._save(c)
        return turn, c

    def interrupt(self, conversation_id, owner_id, turn_id, *, billing_unknown=True):
        """Explicit operator action after stopping the old worker; never replay a node."""
        with self.connection.transaction():
            self._row(conversation_id, owner_id, lock=True)
            row = self.connection.execute(
                "SELECT lease_token FROM conversation_turns WHERE conversation_id=%s AND id=%s",
                (conversation_id, turn_id),
            ).fetchone()
            if row is None:
                raise ConversationConflict("turn_not_found")
            return self.complete(
                conversation_id,
                owner_id,
                turn_id,
                row["lease_token"],
                TurnResult(
                    outcome="dependency_failure",
                    error_code="worker_interrupted",
                    billing_unknown=billing_unknown,
                ),
                interrupted=True,
            )
