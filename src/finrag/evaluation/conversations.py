"""Offline chronological conversation contracts; no semantic-quality or savings score."""

import argparse
import json
import math
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from importlib.metadata import version
from pathlib import Path
from statistics import median
from uuid import uuid4

from langsmith import tracing_context

from finrag.agent.conversation import ConversationCoordinator
from finrag.agent.policy import RunControl, RunPolicy, bind_control
from finrag.agent.state import TurnInput
from finrag.core.config import ROOT
from finrag.core.files import atomic_json, digest, write_jsonl
from finrag.evaluation.benchmark import fraction
from finrag.evaluation.conversation_fixtures import FixedReceiptPorts, FoundationSet

DATASET = ROOT / "data/evaluation/conversation_foundation/fixtures.json"
TECHNICAL = {
    "dependency_failure",
    "invalid_result",
    "budget_exhausted",
    "cancelled",
    "deadline_exceeded",
    "runner_failure",
    "admission_conflict",
}


def score_turn(expected, turn, conversation, trace, outcome):
    """Expected labels enter only after execution. Missing observations fail their checks."""
    result = turn.result if turn else None
    checks = {
        "outcome": outcome == expected.outcome,
        "no_real_provider_calls": bool(result and result.usage.get("provider_calls") == 0),
    }
    if expected.scope_years is not None:
        checks["scope_years"] = bool(
            conversation and (conversation.scope.report_years or []) == expected.scope_years
        )
    if expected.evidence_years is not None:
        checks["evidence_years"] = bool(
            result is not None
            and sorted({e.report_fy for e in result.evidence}) == sorted(expected.evidence_years)
        )
    if expected.query_count is not None:
        checks["query_count"] = bool(
            result is not None and len(result.search_queries) == expected.query_count
        )
    if expected.pending is not None:
        checks["pending"] = bool(
            conversation is not None and bool(conversation.pending) == expected.pending
        )
    for code in expected.rejection_codes:
        checks["rejected:" + code] = bool(
            result
            and any(e["reason"] == code and not e["accepted"] for e in result.evidence_checks)
        )
    for fragment in expected.forbidden_answer_fragments:
        checks["forbidden_claim:" + digest(fragment)[:12]] = bool(
            result is not None and fragment not in result.answer
        )
    if expected.memory_contains is not None:
        memories = [
            s["outputs"].get("memory", {}).get("text", "")
            for s in trace.get("stages", [])
            if s["name"] == "conversation_prepare"
        ]
        checks["memory_receipt_present"] = any(expected.memory_contains in m for m in memories)
    # Admission/dispatch failures have no RunControl, but the runner forbids provider dispatch too.
    if outcome in {"runner_failure", "admission_conflict"}:
        checks["no_real_provider_calls"] = True
    return checks


def run_dialogues(
    repository, dataset: FoundationSet, *, port_factory: Callable = FixedReceiptPorts
):
    guard = RunControl(
        "offline-evaluation-" + uuid4().hex,
        RunPolicy(deadline_seconds=None),
        provider_calls_enabled=False,
    )
    with bind_control(guard), tracing_context(enabled=False):
        return _run_dialogues(repository, dataset, port_factory=port_factory)


def _run_dialogues(repository, dataset: FoundationSet, *, port_factory: Callable):
    """Closed loop with fixed receipts: later turns see actual committed predecessors."""
    rows, traces = [], {}
    owner_id = uuid4().hex
    for dialogue in dataset.dialogues:
        try:
            c = repository.create(owner_id, dialogue.as_of)
            ports = port_factory(repository, owner_id)
        except Exception as exc:  # noqa: BLE001 — retain all planned turns after setup failure.
            for order, fixture in enumerate(dialogue.turns, 1):
                rows.append(
                    {
                        "dialogue_id": dialogue.id,
                        "turn_key": fixture.id,
                        "order": order,
                        "fault_test": dialogue.fault_test,
                        "attempted": False,
                        "committed": False,
                        "outcome": "case_setup_failure",
                        "technical_failure": True,
                        "error_code": type(exc).__name__,
                        "checks": {"case_setup": False},
                        "behavior_pass": False,
                        "usage": {},
                        "resource_events": [],
                        "simulated_usd": "0",
                        "actual_turn": None,
                    }
                )
            continue
        pending_ids = []
        for order, fixture in enumerate(dialogue.turns, 1):
            started, turn, trace, error = time.perf_counter(), None, {}, None
            current = None
            ports.events = []
            try:
                current = repository.get(c.id, owner_id)
                if current.pending and current.pending.id not in pending_ids:
                    pending_ids.append(current.pending.id)
                ports.configure(fixture.environment)
                clarification_id = (
                    (current.pending.id if current.pending else "missing-pending")
                    if fixture.visible.confirmation == "current"
                    else (pending_ids[0] if pending_ids else "missing-pending")
                    if fixture.visible.confirmation == "stale"
                    else None
                )
                message = TurnInput(
                    client_key=fixture.id,
                    expected_revision=current.revision,
                    raw_message=fixture.visible.message,
                    scope_patch=fixture.visible.scope_patch,
                    interaction=fixture.visible.interaction,
                    clarification_id=clarification_id,
                )
                captures = {}
                coordinator = ConversationCoordinator(
                    repository,
                    ports.prepare,
                    ports,
                    enabled=True,
                    trace_sink=lambda tid, data, captures=captures: captures.update({tid: data}),
                )
                if fixture.environment.fault == "dispatch":
                    raise RuntimeError("injected_offline_dispatch_failure")
                turn = coordinator.submit(
                    c.id,
                    owner_id,
                    message,
                    cancelled=lambda fixture=fixture: fixture.environment.fault == "cancel",
                )
                trace = captures.get(turn.id, {})
                outcome = str(turn.result.outcome) if turn.result else "running"
            except Exception as exc:  # noqa: BLE001 — keep failed planned turns, sanitize errors.
                from finrag.serving.conversations import ConversationConflict

                outcome = (
                    "admission_conflict"
                    if isinstance(exc, ConversationConflict)
                    else "runner_failure"
                )
                error = str(exc) if isinstance(exc, ConversationConflict) else type(exc).__name__
            try:
                current = repository.get(c.id, owner_id)
            except Exception:  # noqa: BLE001 — missing state is a failed observation, not success.
                current = None
            checks = score_turn(fixture.expected, turn, current, trace, outcome)
            usage = turn.result.usage if turn and turn.result else {}
            if (
                usage.get("provider_calls", 0)
                or Decimal(usage.get("paid_known_usd", "0"))
                or Decimal(usage.get("paid_unresolved_usd", "0"))
            ):
                raise RuntimeError("offline_provider_cost_invariant_violated")
            resource_events = [
                {
                    "kind": "stage",
                    "name": s["name"],
                    "status": s["status"],
                    "skipped": s.get("skipped", False),
                    "duration_seconds": s.get("duration_seconds"),
                    "operation_id": s.get("operation_id"),
                }
                for s in trace.get("stages", [])
            ]
            resource_events.extend(ports.events)
            row = {
                "dialogue_id": dialogue.id,
                "turn_key": fixture.id,
                "order": order,
                "fault_test": dialogue.fault_test,
                "attempted": True,
                "committed": bool(turn and turn.status == "completed"),
                "outcome": outcome,
                "technical_failure": outcome in TECHNICAL or not turn or turn.status != "completed",
                "error_code": error or (turn.result.error_code if turn and turn.result else None),
                "checks": checks,
                "behavior_pass": all(checks.values()),
                "duration_seconds": time.perf_counter() - started,
                "policy_versions": turn.result.policy_versions if turn and turn.result else {},
                "config_id": digest(RunPolicy().model_dump_json()),
                "scope": current.scope.model_dump(mode="json") if current else None,
                "usage": usage,
                "resource_events": resource_events,
                "environment_receipt": fixture.environment.model_dump(mode="json"),
                "expected_behavior": fixture.expected.model_dump(mode="json"),
                "simulated_usd": str(fixture.environment.simulated_usd),
                "trace_sha256": digest(json.dumps(trace, sort_keys=True, ensure_ascii=False))
                if trace
                else None,
                "actual_turn": turn.model_dump(mode="json") if turn else None,
            }
            rows.append(row)
            traces[f"{dialogue.id}/{fixture.id}"] = trace
    return rows, traces


def aggregate(dataset, rows):
    planned = {(d.id, t.id) for d in dataset.dialogues for t in d.turns}
    by_key = {(r["dialogue_id"], r["turn_key"]): r for r in rows}
    if len(rows) != len(by_key) or not by_key.keys() <= planned:
        raise ValueError("duplicate_or_unknown_result")
    normalized = []
    for d in dataset.dialogues:
        for t in d.turns:
            normalized.append(
                by_key.get(
                    (d.id, t.id),
                    {
                        "dialogue_id": d.id,
                        "turn_key": t.id,
                        "attempted": False,
                        "committed": False,
                        "behavior_pass": False,
                        "technical_failure": True,
                        "outcome": "not_run",
                        "checks": {},
                        "usage": {},
                        "resource_events": [],
                        "simulated_usd": "0",
                    },
                )
            )
    dialogues = []
    for d in dataset.dialogues:
        group = [r for r in normalized if r["dialogue_id"] == d.id]
        dialogues.append(
            {
                "id": d.id,
                "category": d.category,
                "fault_test": d.fault_test,
                "planned_turns": len(d.turns),
                "behavior_pass": all(r["behavior_pass"] for r in group),
                "technical_failures": sum(r["technical_failure"] for r in group),
            }
        )
    durations = sorted(r["duration_seconds"] for r in rows if "duration_seconds" in r)
    calls = sum(r["usage"].get("provider_calls", 0) for r in normalized)
    held = sum(
        (Decimal(r["usage"].get("paid_unresolved_usd", "0")) for r in normalized), Decimal(0)
    )
    spent = sum((Decimal(r["usage"].get("paid_known_usd", "0")) for r in normalized), Decimal(0))
    if calls or spent or held:
        raise ValueError("offline_summary_contains_real_calls_or_cost")
    nominal = [
        r
        for r in normalized
        if not next(d.fault_test for d in dataset.dialogues if d.id == r["dialogue_id"])
    ]
    expected = {(d.id, t.id): t.expected.outcome for d in dataset.dialogues for t in d.turns}
    expected_technical = sum(
        r["technical_failure"] and r["outcome"] == expected[(r["dialogue_id"], r["turn_key"])]
        for r in normalized
    )
    complete = len(rows) == len(planned)
    return {
        "observations_complete": complete,
        "mode": "synthetic_fixed_receipt_closed_loop",
        "dataset_version": dataset.version,
        "planned_conversations": len(dataset.dialogues),
        "planned_turns": len(planned),
        "attempted_turns": sum(r["attempted"] for r in normalized),
        "committed_turns": sum(r["committed"] for r in normalized),
        "turn_behavior_pass": fraction(sum(r["behavior_pass"] for r in normalized), len(planned)),
        "conversation_behavior_pass": fraction(
            sum(d["behavior_pass"] for d in dialogues), len(dialogues)
        ),
        "nominal_turn_behavior_pass": fraction(
            sum(r["behavior_pass"] for r in nominal), len(nominal)
        ),
        "technical_failures_including_injected": sum(r["technical_failure"] for r in normalized),
        "expected_technical_failures": expected_technical,
        "unexpected_technical_failures": sum(r["technical_failure"] for r in normalized)
        - expected_technical,
        "outcomes": dict(Counter(r["outcome"] for r in normalized)),
        "conversations": dialogues,
        "failed_checks": [
            {
                "dialogue_id": r["dialogue_id"],
                "turn_key": r["turn_key"],
                "outcome": r["outcome"],
                "checks": [k for k, v in r["checks"].items() if not v]
                or (["missing_result"] if not r["attempted"] else []),
            }
            for r in normalized
            if not r["behavior_pass"]
        ],
        "policy_versions_seen": {
            phase: sorted(
                {
                    r.get("policy_versions", {}).get(phase)
                    for r in rows
                    if r.get("policy_versions", {}).get(phase)
                }
            )
            for phase in ("memory", "resolution", "retrieval")
        },
        "resources": {
            "stage_counts": dict(
                Counter(
                    e["name"]
                    for r in normalized
                    for e in r["resource_events"]
                    if e["kind"] == "stage"
                )
            ),
            "skipped_stages": dict(
                Counter(
                    e["name"]
                    for r in normalized
                    for e in r["resource_events"]
                    if e["kind"] == "stage" and e["skipped"]
                )
            ),
            "retrieval_sql_attempts": sum(r["usage"].get("sql_attempts", 0) for r in normalized),
            "provider_calls": calls if complete else None,
            "logical_model_calls": sum(r["usage"].get("model_calls", 0) for r in normalized),
            "fixture_lookup_queries": sum(
                len(r.get("actual_turn", {}).get("result", {}).get("search_queries", []))
                for r in normalized
                if r.get("actual_turn") and r["actual_turn"].get("result")
            ),
            "summary_hook_events": sum(
                e["kind"] == "summary_hook" for r in normalized for e in r["resource_events"]
            ),
            "cached_grade_probes": sum(
                e["kind"] == "cached_grade_probe" for r in normalized for e in r["resource_events"]
            ),
        },
        "cost": {
            "actual_api_usd": str(spent) if complete else None,
            "unresolved_usd": str(held) if complete else None,
            "simulated_receipt_usd": str(
                sum((Decimal(r["simulated_usd"]) for r in normalized if r["attempted"]), Decimal(0))
            ),
            "cached_historical_list_usd": str(
                sum(
                    (
                        Decimal(e["historical_list_usd"])
                        for r in normalized
                        for e in r["resource_events"]
                        if e["kind"] == "cached_grade_probe"
                    ),
                    Decimal(0),
                )
            ),
            "provenance": {
                "simulated_receipt_usd": "declared synthetic fixture estimates; not charged",
                "cached_historical_list_usd": "synthetic cached receipt values; not audited bills",
            },
            "measured_savings": None,
            "reason": "No matched real-model conversation/control was run",
        },
        "offline_wall_time": {
            "count": len(durations),
            "median_seconds": median(durations) if durations else None,
            "p95_seconds": durations[math.ceil(0.95 * len(durations)) - 1] if durations else None,
            "interpretation": "local fixture orchestration, not production/model latency",
        },
        "financial_answer_rubric": None,
        "limitations": [
            "Synthetic infrastructure checks, not reviewed financial dialogues",
            "Fixed routing/summary receipts do not establish semantic policy quality",
            "No measured model/token savings",
        ],
    }


def write_report(output, dataset, rows, traces):
    if output.exists():
        raise ValueError("output_already_exists")
    output.mkdir(parents=True)
    summary = aggregate(dataset, rows)
    source_files = [
        "agent/conversation.py",
        "agent/conversation_evidence.py",
        "agent/conversation_mock.py",
        "agent/state.py",
        "agent/policy.py",
        "serving/conversations.py",
        "evaluation/conversations.py",
        "evaluation/conversation_fixtures.py",
    ]
    manifest = {
        "created_at_utc": datetime.now(UTC).isoformat(),
        "dataset_sha256": digest(dataset.model_dump_json()),
        "dataset_hash_method": "SHA256(FoundationSet.model_dump_json())",
        "code_sha256": {
            f"src/finrag/{p}": digest((ROOT / "src/finrag" / p).read_bytes()) for p in source_files
        },
        "serving_config_sha256": digest((ROOT / "configs/serving.json").read_bytes()),
        "run_policy": RunPolicy().model_dump(mode="json"),
        "dependencies": {
            name: version(name)
            for name in (
                "langgraph",
                "langgraph-checkpoint",
                "langgraph-checkpoint-postgres",
                "psycopg",
                "pydantic",
            )
        },
        "git_head": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "git_head_is_not_source_snapshot": True,
        "source_mode": "synthetic_fixture_sources_only",
        "paid_execution_enabled": False,
    }
    atomic_json(output / "manifest.json", manifest)
    write_jsonl(output / "turns.jsonl", rows)
    for key, trace in traces.items():
        if trace:
            atomic_json(output / "traces" / (key + ".json"), trace)
    atomic_json(output / "summary.json", summary)
    lines = [
        "# Conversation foundation offline report",
        "",
        "Synthetic infrastructure contracts; not financial answer quality.",
        "",
        f"- Planned: {summary['planned_conversations']} conversations / {summary['planned_turns']} turns.",
        (
            f"- Behavior checks: {summary['turn_behavior_pass']['numerator']}/{summary['planned_turns']} turns; "
            f"{summary['conversation_behavior_pass']['numerator']}/{summary['planned_conversations']} conversations."
        ),
        f"- Technical failures, including injected faults: {summary['technical_failures_including_injected']}.",
        f"- Actual recorded API cost: {summary['cost']['actual_api_usd'] if summary['observations_complete'] else 'unknown (missing observations)'}. Measured savings: N/A.",
        "",
        "| Conversation | Turns | Behavior checks | Technical failures (incl. injected) |",
        "| --- | ---: | --- | ---: |",
    ]
    lines += [
        f"| {d['id']} | {d['planned_turns']} | {'pass' if d['behavior_pass'] else 'fail'} | {d['technical_failures']} |"
        for d in summary["conversations"]
    ]
    lines += [
        "",
        "## Technical failure observations (including declared injections)",
        "",
        "| Conversation / turn | Outcome | Error code | Recorded trace |",
        "| --- | --- | --- | --- |",
    ]
    for row in rows:
        if row["technical_failure"]:
            key = f"{row['dialogue_id']}/{row['turn_key']}"
            link = f"[trace](traces/{key}.json)" if traces.get(key) else "not recorded; no replay"
            lines.append(
                f"| {key} | {row['outcome']} | {row.get('error_code') or 'N/A'} | {link} |"
            )
    lines += [
        "",
        "See turns.jsonl for per-turn check verdicts, actual outcomes, policies, resource events and trace hashes.",
        "summary.json retains failures/missing results in denominators. Simulated and cached historical costs are separate from actual spend.",
        "Raw local records are private; this report does not replace the financial whole-answer rubric or reviewed dialogue set.",
    ]
    (output / "report.md").write_text("\n".join(lines) + "\n")
    return summary, manifest


def public_receipt(summary, manifest):
    # Fixed allowlist: never copy actual_turn, raw input/output, local owner/IDs or traces.
    allowed = [
        "observations_complete",
        "mode",
        "dataset_version",
        "planned_conversations",
        "planned_turns",
        "attempted_turns",
        "committed_turns",
        "turn_behavior_pass",
        "conversation_behavior_pass",
        "nominal_turn_behavior_pass",
        "technical_failures_including_injected",
        "expected_technical_failures",
        "unexpected_technical_failures",
        "outcomes",
        "conversations",
        "failed_checks",
        "policy_versions_seen",
        "resources",
        "cost",
        "offline_wall_time",
        "financial_answer_rubric",
        "limitations",
    ]
    return {
        "capability_receipt_version": "foundation-v1",
        **{k: summary[k] for k in allowed},
        "identity": manifest,
        "private_records_published": False,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--public-receipt", type=Path)
    args = parser.parse_args(argv)
    if not args.output.resolve().is_relative_to(ROOT / "reports/current"):
        parser.error("private output must be under ignored reports/current")
    if args.output.exists():
        parser.error("output_already_exists; choose a new run directory")
    if args.public_receipt and (
        not args.public_receipt.resolve().is_relative_to(ROOT / "reports/public")
        or args.public_receipt.exists()
    ):
        parser.error("public receipt must be a new file under reports/public")
    dataset = FoundationSet.model_validate_json(args.dataset.read_text())
    from psycopg import sql

    from finrag.core.config import settings
    from finrag.serving.conversations import ConversationRepository

    schema = "finrag_conversations_t" + uuid4().hex
    repo = ConversationRepository(settings().database_url.get_secret_value(), schema)
    try:
        repo.setup()
        rows, traces = run_dialogues(repo, dataset)
        summary, manifest = write_report(args.output, dataset, rows, traces)
        if args.public_receipt:
            atomic_json(args.public_receipt, public_receipt(summary, manifest))
    finally:
        repo.connection.execute(
            sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
        )
        repo.close()
    print(
        json.dumps(
            {
                "mode": summary["mode"],
                "planned_turns": summary["planned_turns"],
                "behavior_pass": summary["turn_behavior_pass"],
                "actual_api_usd": "0",
            }
        )
    )
    if summary["turn_behavior_pass"]["numerator"] != summary["planned_turns"]:
        raise SystemExit(1)
