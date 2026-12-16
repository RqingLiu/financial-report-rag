"""Explicitly budgeted chronological experiment around the real scoped TurnGraph."""

import argparse
import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from time import monotonic

from psycopg import sql

from finrag.agent.comparison_memory import comparison_after_turn
from finrag.agent.conversation import ExistingTurnExecutor, prepare_research_turn
from finrag.agent.conversation_planning import observed_report_ids
from finrag.agent.graph import error_outcome
from finrag.agent.planner import PlanRejected
from finrag.agent.policy import bind_control, terminal_failure
from finrag.agent.runner import execute, finish, lifecycle, release_unused
from finrag.agent.state import Conversation, ConversationTurn, ResolvedIntent, TurnResult
from finrag.core.config import ROOT
from finrag.core.files import atomic_json, digest, read_jsonl
from finrag.evaluation.benchmark import response_text
from finrag.evaluation.conversation_replay import DATASET
from finrag.providers.llm import budget_scope
from finrag.serving.resources import load_config, resources, safe_failure, shared_budget

VERSION = "scoped-dialogue-run-v1"
STOP_ERRORS = {"BudgetExceeded", "ProviderFailure"}


def runtime_schedule(dataset=DATASET):
    """Load model-facing messages only. Keep answers, labels, and receipts outside this path."""
    manifest = json.loads((dataset / "manifest.json").read_text())
    query_file = dataset / "inputs.jsonl"
    if digest(query_file.read_bytes()) != manifest["file_sha256"]["inputs.jsonl"]:
        raise ValueError("conversation_input_hash_mismatch")
    dialogues = read_jsonl(query_file)
    seen = set()
    for dialogue in dialogues:
        if set(dialogue) != {"dialogue_id", "as_of", "turns"}:
            raise ValueError("unexpected_dialogue_inputs")
        for turn in dialogue["turns"]:
            if (
                set(turn) != {"turn_id", "message"}
                or not re.fullmatch(r"[DS]\d+\.T\d+", turn["turn_id"])
                or turn["turn_id"] in seen
                or not turn["turn_id"].startswith(dialogue["dialogue_id"] + ".")
            ):
                raise ValueError("invalid_dialogue_turn")
            seen.add(turn["turn_id"])
    if not manifest.get("include_frozen_controls", True):
        return manifest["version"], dialogues
    stress = next(dialogue for dialogue in dialogues if dialogue["dialogue_id"] == "S01")
    controls = [
        {
            "dialogue_id": "CTRL-missing-baseline",
            "as_of": stress["as_of"],
            "setup_user": "查 AMD FY2025 全公司的合并经营利润。",
            "turns": [
                {"turn_id": "CTRL-missing-baseline", "message": stress["turns"][-1]["message"]}
            ],
        },
        {
            "dialogue_id": "CTRL-ambiguous-issuer",
            "as_of": stress["as_of"],
            "setup_user": "比较 AMD FY2025 和 MU FY2025 的年度总收入。",
            "turns": [
                {
                    "turn_id": "CTRL-ambiguous-issuer",
                    "message": "两家里只留一家，我想看它的收入，换算成十亿美元。",
                }
            ],
        },
    ]
    return manifest["version"], dialogues + controls


def new_turn(conversation, sequence, item):
    return ConversationTurn(
        id=item["turn_id"],
        conversation_id=conversation.id,
        sequence=sequence,
        started_at=datetime.now(UTC).isoformat(),
        input={
            "client_key": item["turn_id"],
            "expected_revision": sequence - 1,
            "raw_message": item["message"],
        },
    )


def completed(turn, trace):
    """Persist only the actual outcome. The scope adapter ignores failed intent/assistant prose."""
    if saved := trace.get("presentation_run_receipt"):
        return turn.model_copy(update={"status": "completed", "result": TurnResult.model_validate(saved)})
    outcome = trace["agent"]["outcome"]
    resolution = trace.get("conversation_resolution") or {}
    return turn.model_copy(
        update={
            "status": "completed",
            "result": TurnResult(
                outcome=outcome,
                answer=response_text(trace) if not trace.get("error") else "",
                resolved_intent=ResolvedIntent.model_validate(resolution["intent"])
                if resolution
                else None,
                comparison_definition=trace.get("comparison_definition"),
                error_code=(trace.get("error") or {}).get("code"),
                report_document_ids=observed_report_ids(trace),
                retained_result_ids=resolution.get("retained_result_ids", []),
            ),
        }
    )


def run_dialogue(dialogue, callback, *, initial_history=(), presentation_reuse=False):
    """Invoke one arm, in turn order. A false callback result halts further work."""
    c = Conversation(
        id=dialogue["dialogue_id"],
        owner_id="local-evaluation",
        default_as_of=dialogue["as_of"],
        created_at="evaluation",
    )
    history = list(initial_history)
    if any(
        item.conversation_id != c.id or item.status != "completed" or item.sequence != sequence
        for sequence, item in enumerate(history, 1)
    ):
        raise ValueError("invalid_conversation_history_prefix")
    if {item.id for item in history} & {item["turn_id"] for item in dialogue["turns"]}:
        raise ValueError("conversation_history_replays_scheduled_turn")
    for previous in history:
        if previous.result and previous.can_update_context:
            c.comparison_baseline = comparison_after_turn(
                c.comparison_baseline, previous, previous.result
            )
    if dialogue.get("setup_user"):
        if history:
            raise ValueError("conversation_history_conflicts_with_setup")
        seed = new_turn(c, 1, {"turn_id": c.id + "-setup", "message": dialogue["setup_user"]})
        # This control seed is prior user context only. No synthetic answer or confirmation.
        history.append(seed.model_copy(update={"status": "completed"}))
    for item in dialogue["turns"]:
        turn = new_turn(c, len(history) + 1, item)
        try:
            prepared = prepare_research_turn(c, turn, history, presentation_reuse=presentation_reuse)
        except ValueError as exc:
            raise PlanRejected("conversation_input_invalid") from exc
        trace, continue_run = callback(turn, prepared)
        finished = completed(turn, trace)
        history.append(finished)
        if finished.can_update_context:
            c.comparison_baseline = comparison_after_turn(
                c.comparison_baseline, finished, finished.result
            )
        if not continue_run:
            return False
    return True


def verify_schedule(dialogues, *, initial_history_by_dialogue=None):
    traces = []
    prefixes = initial_history_by_dialogue or {}

    def check(turn, prepared):
        assert prepared.request.question == turn.input.raw_message
        context = prepared.planning_context.model_dump(mode="json")
        assert len(context["recent_users"]) <= 2
        assert context["comparison"] is None  # natural turns never receive oracle confirmation
        assert not any(x["turn_id"] == turn.id for x in context["recent_users"])
        traces.append(
            {
                "turn": turn.id,
                "as_of": str(prepared.request.as_of),
                "comparison_status": context["comparison_status"],
                "visible_turn_ids": [x["turn_id"] for x in context["recent_users"]],
            }
        )
        return {"agent": {"outcome": "dependency_failure"}}, True

    for dialogue in dialogues:
        assert run_dialogue(
            dialogue, check, initial_history=prefixes.get(dialogue["dialogue_id"], ())
        )
    return traces


def publication_snapshot(store):
    catalog = store.catalog()
    return {
        "index_id": store.index_id,
        "documents": {f.id: f.model_dump(mode="json") for f in catalog.filings},
        "catalog": catalog.companies,
        "indexed_documents": [
            dict(row)
            for row in store.connection.execute(
                sql.SQL(
                    "SELECT document_id, signature, chunks FROM {} "
                    "WHERE index_id=%s ORDER BY document_id"
                ).format(store.table("publications")),
                (store.index_id,),
            )
        ],
    }


def execute_with_presentation(prepared, turn, cfg, store, model, embedder, ce=None):
    """Use the same opt-in conversation adapter as the live service."""
    trace, control = lifecycle(prepared.request, cfg, query_id=turn.id)
    with bind_control(control):
        try:
            result = ExistingTurnExecutor(cfg, store, model, embedder, ce)(prepared, turn, trace, control)
            control.check()
        except Exception as exc:  # noqa: BLE001 — same terminal boundary as the live coordinator.
            exc = terminal_failure(exc, control)
            error = safe_failure(exc)
            trace.data.update(status="error", error=error)
            result = TurnResult(outcome=error_outcome(exc), error_code=error["code"])
    final = release_unused(trace, control, {"outcome": result.outcome})
    if trace.data.get("cleanup_error"):
        result = TurnResult(outcome=final["outcome"], error_code=trace.data["cleanup_error"]["code"])
    finish(trace, control, final, (trace.data.get("agent") or {}).get("transitions", []))
    trace.data["presentation_run_receipt"] = result.model_dump(mode="json")
    return trace.data


def run_live(
    out, batch, dialogues, version, *, initial_history_by_dialogue=None, expected_publication=None,
    config_path=None, operation_budget=None,
):
    if out.exists():
        raise ValueError("choose a new run directory; never replay an uncertain paid turn")
    cfg = load_config(config_path)
    if cfg.engine != "langgraph":
        raise ValueError("scoped_evaluation_requires_langgraph")
    budget = operation_budget if operation_budget is not None else shared_budget(cfg)
    prefixes = initial_history_by_dialogue or {}
    scope = "conversation-live:" + digest(str(out.resolve()))
    out.mkdir(mode=0o700, parents=True)
    with budget_scope(scope, batch):
        before = budget.snapshot()
        reserved = Decimal(before["unresolved_reserved_usd"])
        remaining = (
            Decimal(before["stop_usd"]) - Decimal(before["known_peak_list_cost_usd"]) - reserved
        )
        if (
            batch >= remaining
            or Decimal(before["batch"]["known_usd"])
            or Decimal(before["batch"]["unresolved_usd"])
        ):
            raise ValueError("insufficient_shared_budget_or_existing_scope")
        budget.check_halt()
        resource_options = {"operation_budget": operation_budget} if operation_budget is not None else {}
        with resources(cfg, **resource_options) as (store, model, embedder, ce):
            fixed = publication_snapshot(store)
            if expected_publication is not None and fixed != expected_publication:
                raise ValueError("publication_differs_from_baseline")
            state = {
                "version": VERSION,
                "dataset_version": version,
                "scope": scope,
                "batch_cap_usd": str(batch),
                "budget_before": before,
                "publication": fixed,
                "config": cfg.model_dump(mode="json"),
                "code_sha256": {
                    str(path.relative_to(ROOT)): digest(path.read_bytes())
                    for path in sorted((ROOT / "src/finrag").rglob("*.py"))
                },
                "planned": [t["turn_id"] for d in dialogues for t in d["turns"]],
                "attempted": [],
            }
            if prefixes:
                state["initial_history_turn_ids"] = {
                    dialogue_id: [item.id for item in history]
                    for dialogue_id, history in prefixes.items()
                }
            atomic_json(out / "manifest.json", state)

            def run(turn, prepared):
                if publication_snapshot(store) != fixed:
                    raise RuntimeError("publication_changed_stop")
                atomic_json(out / "inflight.json", {"turn_id": turn.id})
                start = monotonic()
                trace = (
                    execute_with_presentation(prepared, turn, cfg, store, model, embedder, ce)
                    if cfg.presentation_reuse else execute(
                    prepared.request,
                    cfg,
                    store,
                    model,
                    embedder,
                    ce,
                    query_id=turn.id,
                    conversation_planning=prepared.planning_context,
                    )
                )
                trace["end_to_end_seconds"] = monotonic() - start
                trace["conversation_eval"] = {
                    "dialogue_id": turn.conversation_id,
                    "sequence": turn.sequence,
                    "planning_context": prepared.planning_context.model_dump(mode="json"),
                }
                atomic_json(out / "traces" / f"{turn.id}.json", trace)
                (out / "inflight.json").unlink()
                outcome = trace["agent"]["outcome"]
                state["attempted"].append({"turn_id": turn.id, "outcome": outcome})
                state["budget_after"] = budget.snapshot()
                atomic_json(out / "manifest.json", state)
                print(turn.id, outcome, state["budget_after"]["batch"]["known_usd"], flush=True)
                error = trace.get("error") or {}
                batch_state = state["budget_after"]["batch"]
                return trace, not (
                    Decimal(batch_state["unresolved_usd"])
                    or state["budget_after"]["halted"]
                    or error.get("type") in STOP_ERRORS
                    or outcome in {"budget_exhausted", "cancelled"}
                )

            try:
                for dialogue in dialogues:
                    if not run_dialogue(
                        dialogue, run, initial_history=prefixes.get(dialogue["dialogue_id"], ()),
                        presentation_reuse=cfg.presentation_reuse,
                    ):
                        state["stop_reason"] = "budget_or_provider_stop"
                        break
            finally:
                state["budget_after"] = budget.snapshot()
                atomic_json(out / "manifest.json", state)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--batch-usd", type=Decimal)
    parser.add_argument("--config", type=Path, help="Serving profile for an explicitly budgeted live run")
    args = parser.parse_args(argv)
    out = args.out.resolve()
    if not out.is_relative_to(ROOT / "reports/current"):
        parser.error("keep private run artifacts under reports/current")
    version, dialogues = runtime_schedule()
    cases = verify_schedule(dialogues)
    if args.live:
        if args.batch_usd is None or not args.batch_usd.is_finite() or args.batch_usd <= 0:
            parser.error("--live requires an explicitly approved --batch-usd")
        run_live(out, args.batch_usd, dialogues, version, config_path=args.config)
    else:
        if args.batch_usd is not None or args.config is not None:
            parser.error("--batch-usd and --config are only for --live")
        if out.exists():
            parser.error("choose a new preflight directory")
        atomic_json(
            out / "preflight.json",
            {
                "version": VERSION,
                "dataset_version": version,
                "provider_calls": 0,
                "planned_turns": len(cases),
                "cases": cases,
            },
        )
        print(f"Offline schedule and history isolation verified for {len(cases)} cases.")
