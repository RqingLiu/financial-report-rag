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

from finrag.agent.comparison_memory import comparison_after_turn
from finrag.agent.conversation_layers import apply_baseline_mutation
from finrag.agent.state import (
    Conversation,
    ConversationTurn,
    TurnInput,
    TurnResult,
)

SCHEMA_VERSION = "finrag.conversations:1"
APP_TABLES = ("conversations", "conversation_turns", "conversation_evidence")


class ConversationConflict(RuntimeError):
    """Stable error codes only; SQL/credentials are not part of a public error."""


def namespace(value):
    if not re.fullmatch(r"finrag_conversations(?:_live|_t[a-f0-9]{32})?", value):
        raise ValueError("invalid_conversation_namespace")
    return value


def now():
    return datetime.now(UTC).isoformat()


class ConversationRepository:
    def __init__(self, dsn, schema="finrag_conversations"):
        self.schema = namespace(schema)
        self.connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
        # Omit public: missing application tables must never fall back to source tables.
        self.connection.execute(
            sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(self.schema))
        )
        self.connection.execute("SET statement_timeout TO '5s'")
        self.connection.execute("SET lock_timeout TO '3s'")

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
            self.connection.info.dsn, autocommit=True, row_factory=dict_row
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
            "SELECT data FROM conversation_turns WHERE conversation_id=%s AND sequence<%s "
            "AND status='completed' ORDER BY sequence DESC LIMIT %s",
            (conversation_id, before, limit),
        ).fetchall()
        return [ConversationTurn.model_validate(row["data"]) for row in reversed(rows)]

    def admit(self, conversation_id, owner_id, message: TurnInput):
        """Return (turn, private execution token or None). No transaction spans execution."""
        fingerprint = hashlib.sha256(
            json.dumps(
                message.model_dump(
                    mode="json",
                    exclude={"comparison_patch"} if message.comparison_patch is None else None,
                ),
                sort_keys=True,
            ).encode()
        ).hexdigest()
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

    def complete(
        self, conversation_id, owner_id, turn_id, token, result: TurnResult, *, interrupted=False
    ):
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
            for e in result.evidence:
                if e.source_turn_id == turn.id:
                    continue
                origins = self.connection.execute(
                    "SELECT data FROM conversation_evidence WHERE conversation_id=%s AND turn_id=%s",
                    (c.id, e.source_turn_id),
                ).fetchall()
                identity = lambda d: {
                    k: v for k, v in d.items() if k not in {"id", "validation_version"}
                }
                if not any(
                    identity(r["data"]) == identity(e.model_dump(mode="json")) for r in origins
                ):
                    raise ValueError("foreign_evidence_turn")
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
            # Validate the whole commit before modifying durable rows.
            scope = turn.input.scope_patch.apply(c.scope)
            comparison = comparison_after_turn(
                c.comparison_baseline, turn, result, interrupted=interrupted
            )
            baselines = apply_baseline_mutation(c, turn, result, interrupted=interrupted)
            turn.result, turn.ended_at = result, now()
            turn.status = "interrupted" if interrupted else "completed"
            self.connection.execute(
                "UPDATE conversation_turns SET status=%s,data=%s WHERE id=%s",
                (turn.status, Jsonb(turn.model_dump(mode="json")), turn.id),
            )
            for e in result.evidence:
                self.connection.execute(
                    "INSERT INTO conversation_evidence VALUES (%s,%s,%s,%s)",
                    (c.id, turn.id, e.id, Jsonb(e.model_dump(mode="json"))),
                )
            c.scope = scope
            c.comparison_baseline = comparison
            c.baseline_registry = baselines
            for key in [
                *turn.input.scope_patch.clear,
                *turn.input.scope_patch.set.model_fields_set,
            ]:
                c.scope_sources[key] = turn.id
            c.revision += 1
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
            elif c.pending:
                c.pending = c.pending.model_copy(update={"scope_revision": c.revision})
            c.active_turn_id = None
            if result.billing_unknown:
                c.status = "reconciliation_required"
            self._save(c)
        return turn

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
