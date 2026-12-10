"""Provider-free comparison of the financial tool and supervisor candidates."""

import argparse
import json
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from pathlib import Path
from statistics import median
from time import perf_counter

from finrag.agent.conversation import prepare_research_turn
from finrag.agent.policy import RunControl, RunPolicy, bind_control
from finrag.agent.state import Conversation, ConversationTurn, TurnInput, TurnResult
from finrag.core.config import ROOT
from finrag.core.files import atomic_json, digest, read_jsonl
from finrag.core.tracing import Trace
from finrag.financial.workflow import FinancialTurnExecutor, choose_dispatch
from finrag.serving.resources import load_config, resources

AS_OF = date(2026, 3, 1)
MIXED = "AMD 和 MU FY2025 合并营收分别是多少，并解释管理层如何描述增长。"
CONTEXT = "AMD FY2025 合并营收是多少？"
RECALL = "回到 AMD FY2024，按之前的口径。"
NUMERIC = (
    ("AMD FY2025 合并营收是多少？", AS_OF, "answered", "34,639"),
    ("MU FY2025 合并净利润是多少？", AS_OF, "answered", "8,539"),
    ("NVDA FY2025 合并毛利是多少？", date(2025, 2, 25), "insufficient_evidence", ""),
    ("NVDA FY2025 合并毛利是多少？", date(2025, 2, 26), "answered", "97,858"),
    ("AMZN FY2025 合并自由现金流代理值是多少？", AS_OF, "insufficient_evidence", ""),
)


class FixedResearch:
    """Stand-in for the unchanged research executor. Never invokes a provider."""

    def __init__(self, store, config):
        self.store, self.config, self.calls = store, config, []

    def __call__(self, prepared, turn, trace, control):
        self.calls.append(prepared)
        if prepared.explanation_only:
            plan = prepared.plan
            catalog = self.store.catalog()
            evidence, sections = [], []
            for index, (scope, need) in enumerate(zip(plan.companies, plan.needs, strict=True), 1):
                doc = catalog.documents(scope, plan.as_of)[0]
                citation = f"E{index}"
                evidence.append({"document_id": doc, "citation": citation})
                sections.append({"need_id": need.id, "status": "supported",
                                 "answer": f"Fixed research receipt [{citation}].", "citations": [citation]})
            trace.data.update(
                generation={"structured_answer": {"sections": sections}},
                runtime_evidence=evidence,
            )
        return TurnResult(outcome="answered", answer="Fixed research receipt.", route="retrieve_full")


def run(executor, question, *, sequence=1, history=(), cutoff=AS_OF):
    turn = ConversationTurn(
        id=f"turn-{sequence}", conversation_id="fixture", sequence=sequence,
        input=TurnInput(client_key=f"fixture-{sequence}", expected_revision=sequence - 1, raw_message=question),
        started_at="fixture",
    )
    conversation = Conversation(id="fixture", owner_id="fixture", created_at="fixture", default_as_of=cutoff)
    trace = Trace(turn.id, {})
    control = RunControl(turn.id, RunPolicy(), provider_calls_enabled=False)
    prepared = prepare_research_turn(conversation, turn, history, layered_baselines=True)
    with bind_control(control):
        result = executor(prepared, turn, trace, control)
    assert control.provider_calls == 0 and not control.held and not control.spent
    return turn.model_copy(update={"status": "completed", "result": result}), trace.data


def pilot(config, supervisor):
    with resources(config, models=False) as (store, *_):
        legacy = FixedResearch(store, config)
        archive = []
        executor = FinancialTurnExecutor(legacy, supervised=supervisor, read_older=lambda *_: archive)
        for question, cutoff, outcome, amount in NUMERIC:
            turn, _ = run(executor, question, cutoff=cutoff)
            assert turn.result.outcome == outcome and amount in turn.result.answer, turn.result.answer
        mixed, trace = run(executor, MIXED)
        assert mixed.result.outcome == "answered"
        assert all(inline in mixed.result.answer for inline in ("34,639", "37,378", "Fixed research receipt"))
        assert len(legacy.calls) == 1
        explanation_only = legacy.calls[0].explanation_only
        assert explanation_only == supervisor
        dispatch = [s["outputs"] for s in trace["stages"] if s["name"] in {"supervisor", "financial_tool_route"}]
        joined = next(s["outputs"] for s in trace["stages"] if s["name"] == "financial_join")
        before, _ = run(executor, CONTEXT, sequence=1)
        other, _ = run(executor, "MU FY2025 合并净利润是多少？", sequence=2, history=[before])
        later, _ = run(executor, "NVDA FY2025 合并毛利是多少？", sequence=3, history=[other, before])
        archive.append(before)
        recalled, _ = run(executor, RECALL, sequence=4, history=[later, other])
        assert "25,785" in recalled.result.answer
        assert recalled.result.resolved_intent.history_source_turn_ids == [before.id]
        narrative, _ = run(executor, "财报提到了哪些供应风险？")
        assert narrative.result.answer == "Fixed research receipt."
        return {
            "index_id": store.index_id,
            "numeric_checks_pass": len(NUMERIC), "numeric_checks_total": len(NUMERIC),
            "mixed_fixture_pass": True, "mixed_explanation_only": explanation_only,
            "history_anchor_recovered": True, "qualitative_fixture_pass": True,
            "mixed_dispatch": dispatch[0]["route"], "mixed_join": joined,
        }


def history_comparison(config, source):
    """Keep all admitted single-value probes, including incorrect or failed candidates."""
    labels = {
        row["turn_id"]: row["number_check"] for row in read_jsonl(
            ROOT / "data/evaluation/conversation_memory_acceptance_draft/labels.jsonl"
        )
        if row.get("number_check")
    }
    rows = []
    with resources(config, models=False) as (store, *_):
        legacy = FixedResearch(store, config)
        catalog = store.catalog()
        candidates = [FinancialTurnExecutor(legacy, supervised=mode) for mode in (False, True)]
        for path in sorted(source.glob("*/window-snapshots.jsonl")):
            for snapshot in read_jsonl(path):
                old = ConversationTurn.model_validate(snapshot["turn"])
                result = old.result
                label = labels.get(old.input.client_key)
                if not result or not result.disclosure_as_of or label is None:
                    continue
                # The source-only replay admits no dialogue, no reference answers, and no old write.
                if old.input.clarification_id or old.input.scope_patch.set.model_fields_set or old.input.comparison_patch:
                    continue
                standalone = old.model_copy(update={"sequence": 1, "result": None, "status": "running"})
                conversation = Conversation(
                    id=old.conversation_id, owner_id="fixture", created_at="fixture",
                    default_as_of=result.disclosure_as_of,
                )
                prepared = prepare_research_turn(conversation, standalone, [])
                dispatch = choose_dispatch(prepared, standalone, catalog)
                if not dispatch or dispatch.research or dispatch.task.operation != "lookup" or len(dispatch.task.targets) != 1:
                    continue
                target, = dispatch.task.targets
                b, trace = run(candidates[0], old.input.raw_message, cutoff=result.disclosure_as_of)
                c, _ = run(candidates[1], old.input.raw_message, cutoff=result.disclosure_as_of)
                records = next(s["outputs"]["values"] for s in trace["stages"] if s["name"] == "financial_data")
                amount = Decimal(records[0]["value"]) if records else None
                expected = Decimal(label["expected_usd_million"]) * 1_000_000
                shown = f"{int(expected.scaleb(-6)):,}"
                rows.append({
                    "turn": old.input.client_key, "issuer": target.ticker, "fact_fy": target.year,
                    "metric": dispatch.task.metric, "a_outcome": result.outcome,
                    "a_expected_number_appears": shown in result.answer,
                    "b_outcome": b.result.outcome, "c_outcome": c.result.outcome,
                    "b_expected_number_verified": amount == expected,
                    "c_same_as_b": b.result.answer == c.result.answer and b.result.outcome == c.result.outcome,
                    "a_saved_provider_attempts": result.usage.get("provider_calls"),
                    "a_saved_list_cost_usd": result.usage.get("paid_known_usd"),
                })
    return rows


def load_batch(config, supervisor, concurrency, n):
    def one(_):
        started = perf_counter()
        with resources(config, models=False) as (store, *_):
            executor = FinancialTurnExecutor(FixedResearch(store, config), supervised=supervisor)
            turn, _ = run(executor, CONTEXT)
            assert turn.result.outcome == "answered"
        return perf_counter() - started

    started = perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        durations = list(pool.map(one, range(n)))
    return durations, perf_counter() - started


def load_probe(config):
    results = {"B": [], "C": []}
    for concurrency in (1, 2):
        batches = {"B": [], "C": []}
        for order in (("B", "C"), ("C", "B"), ("B", "C"), ("C", "B")):
            for arm in order:
                batches[arm].append(load_batch(config, arm == "C", concurrency, 24))
        for arm, measurements in batches.items():
            results[arm].append(load_summary(measurements, concurrency))
    return results


def load_summary(measurements, concurrency):
    durations = sorted(duration for batch, _ in measurements for duration in batch)
    elapsed = sum(seconds for _, seconds in measurements)
    n = len(durations)
    return {
        "requests": n, "concurrency": concurrency, "model_calls": 0,
        "p50_ms": round(1000 * median(durations), 2),
        "p95_ms": round(1000 * durations[math.ceil(0.95 * n) - 1], 2),
        "completed_per_second": round(n / elapsed, 2),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--saved-runs", type=Path)
    parser.add_argument("--config", type=Path)
    args = parser.parse_args(argv)
    profile = args.config or ROOT / "configs/serving.json"
    cfg = load_config(profile)
    results = {
        "schema_version": 1, "configuration_sha256": digest(profile.read_bytes()),
        "method": "published PostgreSQL, provider-free candidate execution, fixed research receipts",
        "a_b_c_same_question_numeric_probes": history_comparison(cfg, args.saved_runs) if args.saved_runs else [],
        "candidate_checks": {"B": pilot(cfg, False), "C": pilot(cfg, True)},
        "numeric_load_only": load_probe(cfg),
        "new_provider_calls": 0, "new_provider_cost_usd": "0",
    }
    atomic_json(args.output, results)
    print(json.dumps(results, ensure_ascii=False))


if __name__ == "__main__":
    main()
