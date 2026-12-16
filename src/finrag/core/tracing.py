"""Explicit local spans. Only allowlisted request data is handed to this recorder."""

import hashlib
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4


def callsite(frame):
    """Best-effort source identity; failure must not alter a paid operation."""
    try:
        from .config import ROOT

        root = ROOT
        path = Path(frame.f_code.co_filename).resolve()
        if not path.is_relative_to(root) or path.suffix != ".py":
            return None
        return {
            "path": str(path.relative_to(root)),
            "function": frame.f_code.co_qualname,
            "line": frame.f_lineno,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
    except (OSError, ValueError, AttributeError):
        return None


class Trace:
    def __init__(self, query_id, inputs, on_event=None, *, run_id=None):
        self.data = {
            "schema_version": 2,
            "run_id": run_id or uuid4().hex,
            "query_id": query_id,
            "created_at": datetime.now(UTC).isoformat(),
            "backend": "local_only",
            "inputs": inputs,
            "stages": [],
            "status": "running",
        }
        self.stack = []
        self.on_event = on_event
        self.sequence = 0
        self.operation_id = None
        self.data["event_index"] = []

    def emit(self, kind, row):
        # Additive, bounded observation metadata. Observers never own execution.
        self.sequence += 1
        event = {
            **row,
            "event_version": 2,
            "sequence": self.sequence,
            "kind": kind,
            "run_id": self.data["run_id"],
            "query_id": self.data["query_id"],
        }
        self.data["event_index"].append(
            {k: event[k] for k in ("sequence", "kind", "id", "operation_id", "node") if k in event}
        )
        if self.on_event:
            try:
                self.on_event(kind, event)
            except Exception:  # noqa: BLE001, S110 — observers cannot trigger retries
                pass

    @contextmanager
    def stage(self, name, inputs=None):
        row = {
            "id": uuid4().hex,
            "parent_id": self.stack[-1] if self.stack else None,
            "name": name,
            "operation_id": self.operation_id,
            "inputs": inputs or {},
            "outputs": {},
            "status": "running",
            "started_at": datetime.now(UTC).isoformat(),
            "source": callsite(sys._getframe(2)),
        }
        self.data["stages"].append(row)
        self.stack.append(row["id"])
        started = time.perf_counter()
        self.emit("stage_started", row)
        try:
            yield row
            row["status"] = "ok"
        except Exception as exc:
            row["status"] = "error"
            # Exception bodies can contain headers or provider responses; never serialize them.
            row["error_type"] = type(exc).__name__
            raise
        finally:
            row["duration_seconds"] = time.perf_counter() - started
            row["ended_at"] = datetime.now(UTC).isoformat()
            self.stack.pop()
            self.emit("stage_finished", row)
