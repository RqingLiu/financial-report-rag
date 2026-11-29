"""F7 contract evaluation is not a financial-quality or measured-cost benchmark."""

import copy
import json
import os
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError
from test_conversation_repository import repo as repo  # noqa: PLC0414 — pytest fixture re-export

from finrag.evaluation.conversation_fixtures import (
    CachedGradeProbe,
    FixedReceiptPorts,
    FoundationSet,
    SummaryReceipt,
    cached_probe,
    summary_view,
)
from finrag.evaluation.conversations import (
    DATASET,
    aggregate,
    public_receipt,
    run_dialogues,
    write_report,
)
from finrag.providers.llm import Budget, PaidClient

DB = pytest.mark.skipif(
    os.getenv("FINRAG_CONVERSATION_INTEGRATION") != "1",
    reason="opt-in disposable conversation PostgreSQL",
)


def fixture_set(*ids):
    data = json.loads(DATASET.read_text())
    if ids:
        data["dialogues"] = [d for d in data["dialogues"] if d["id"] in ids]
    return FoundationSet.model_validate(data)


def prior(key, answer="actual failed output"):
    return SimpleNamespace(
        id="server-" + key,
        status="completed",
        input=SimpleNamespace(client_key=key, raw_message="visible " + key),
        result=SimpleNamespace(answer=answer),
    )


def test_summary_hooks_use_actual_prefixes_reject_future_anchors_and_keep_old_correction():
    history = [prior("t1"), prior("t2", "explicit correction"), prior("t3"), prior("t4", "")]
    receipt = SummaryReceipt(
        text="Derived summary anchored to old correction", anchor_keys=["t2"], recent_turns=1
    )
    events = []
    memory = summary_view(receipt, history, events)
    assert memory.source_turn_ids == ["server-t2", "server-t4"]
    assert '"assistant": ""' in memory.text and "explicit correction" not in memory.text
    assert events[0]["anchor_count"] == 1 and events[0]["recent_turn_count"] == 1
    bad = summary_view(receipt.model_copy(update={"anchor_keys": ["future-t5"]}), history, [])
    assert bad.error_code == "missing_or_future_anchor" and not bad.text
    huge = [prior("t1", "x" * 25000)]
    assert (
        summary_view(receipt.model_copy(update={"anchor_keys": ["t1"]}), huge, []).error_code
        == "memory_budget_exceeded"
    )


def test_cached_grade_probe_has_no_end_to_end_saving_or_runtime_selection_claim():
    probe = CachedGradeProbe(
        grades=[{"candidate_id": "b", "grade": 2}, {"candidate_id": "a", "grade": 4}],
        historical_list_usd="0.02",
    )
    event = cached_probe(probe)
    assert event["selected_ids"] == ["a", "b"]
    assert event["new_api_cost_usd"] == "0" and event["historical_list_usd"] == "0.02"
    assert event["measured_savings"] is None and "not_used_by_runtime" in event["mode"]
    with pytest.raises(ValidationError):
        CachedGradeProbe(
            grades=[{"candidate_id": "a", "grade": 4}, {"candidate_id": "a", "grade": 0}]
        )


def test_all_planned_turns_and_dialogues_stay_in_denominator_if_results_missing():
    dataset = fixture_set()
    summary = aggregate(dataset, [])
    assert summary["turn_behavior_pass"] == {"value": 0, "numerator": 0, "denominator": 39}
    assert summary["conversation_behavior_pass"] == {"value": 0, "numerator": 0, "denominator": 10}
    assert summary["technical_failures_including_injected"] == 39
    assert summary["outcomes"] == {"not_run": 39}
    assert summary["cost"]["actual_api_usd"] is None and summary["cost"]["measured_savings"] is None
    assert summary["offline_wall_time"]["p95_seconds"] is None
    assert summary["financial_answer_rubric"] is None
    with pytest.raises(ValueError, match="duplicate_or_unknown"):
        aggregate(dataset, [{"dialogue_id": "unknown", "turn_key": "t1"}])


def test_provider_guard_also_covers_port_factory_before_any_turn_dispatch(tmp_path):
    calls = []

    def transport(request):
        calls.append(1)
        raise AssertionError("network must not be reached")

    ledger = tmp_path / "never-created.jsonl"

    def forbidden_factory(*args):
        with httpx.Client(transport=httpx.MockTransport(transport)) as client:
            PaidClient(client, Budget(ledger)).post(
                "https://example.test", {}, Decimal(".01"), "test", "forbidden"
            )

    repository = SimpleNamespace(create=lambda *a: SimpleNamespace(id="stub"))
    data = fixture_set("explicit_correction")
    rows, _ = run_dialogues(repository, data, port_factory=forbidden_factory)
    summary = aggregate(data, rows)
    assert summary["turn_behavior_pass"]["numerator"] == 0 and summary["planned_turns"] == 3
    assert summary["outcomes"] == {"case_setup_failure": 3}
    assert not calls and not ledger.exists()


@DB
def test_full_chronological_fixture_suite_costs_failures_and_reproducible_report(repo, tmp_path):
    dataset = fixture_set()
    rows, traces = run_dialogues(repo, dataset)
    summary, manifest = write_report(tmp_path / "private-run", dataset, rows, traces)
    assert summary["turn_behavior_pass"]["numerator"] == summary["planned_turns"] == 39
    assert summary["conversation_behavior_pass"]["numerator"] == 10
    assert summary["technical_failures_including_injected"] == 5
    assert summary["committed_turns"] == 37 and summary["attempted_turns"] == 39
    assert (
        summary["resources"]["provider_calls"] == summary["resources"]["logical_model_calls"] == 0
    )
    assert (
        summary["resources"]["summary_hook_events"] == 3
        and summary["resources"]["cached_grade_probes"] == 1
    )
    assert (
        summary["cost"]["actual_api_usd"] == "0"
        and summary["cost"]["simulated_receipt_usd"] == "0.039"
    )
    assert (
        summary["cost"]["cached_historical_list_usd"] == "0.02"
        and summary["cost"]["measured_savings"] is None
    )
    long = [r for r in rows if r["dialogue_id"] == "long_history_summary_hooks"]
    assert len(long) == 15 and all(r["scope"]["report_years"] == [2025] for r in long[1:])
    assert (
        "stale summary says FY2024"
        in traces["long_history_summary_hooks/t15"]["stages"][0]["outputs"]["memory"]["text"]
    )
    failure = [r for r in rows if r["dialogue_id"] == "failure_prefixes"]
    assert failure[0]["actual_turn"] is None and failure[2]["actual_turn"]["result"]["answer"] == ""
    assert failure[-1]["actual_turn"]["result"]["outcome"] == "answered"
    public = public_receipt(summary, manifest)
    blob = json.dumps(public)
    for text in ["owner_id", "raw_message", "DEMO 的收入", "actual_turn", "server-t"]:
        assert text not in blob
    assert (
        public["financial_answer_rubric"] is None and public["private_records_published"] is False
    )
    report = (tmp_path / "private-run/report.md").read_text()
    assert "failure_prefixes/t3" in report and "[trace](traces/failure_prefixes/t3.json)" in report
    assert "not recorded; no replay" in report
    with pytest.raises(ValueError, match="already_exists"):
        write_report(tmp_path / "private-run", dataset, rows, traces)
    missing = aggregate(dataset, rows[:-1])
    assert (
        missing["turn_behavior_pass"]["denominator"] == 39
        and missing["turn_behavior_pass"]["numerator"] == 38
    )
    assert (
        missing["conversation_behavior_pass"]["denominator"] == 10
        and missing["conversation_behavior_pass"]["numerator"] == 9
    )
    assert missing["cost"]["actual_api_usd"] is None
    unknown = copy.deepcopy(rows)
    unknown[0]["usage"]["paid_unresolved_usd"] = ".01"
    with pytest.raises(ValueError, match="real_calls_or_cost"):
        aggregate(dataset, unknown)
    with pytest.raises(ValueError, match="duplicate_or_unknown"):
        aggregate(dataset, [*rows, rows[0]])


@DB
def test_changing_expected_labels_cannot_change_runtime_inputs_or_answers(repo):
    original = fixture_set("explicit_correction")
    altered = original.model_copy(deep=True)
    altered.dialogues[0].turns[0].expected.outcome = "clarification_required"
    sentinel = "GOLD_ONLY_MUST_NOT_ENTER_RUNTIME"
    altered.dialogues[0].turns[0].expected.memory_contains = sentinel

    class SpyPorts(FixedReceiptPorts):
        def configure(self, current):
            assert sentinel not in current.model_dump_json()
            super().configure(current)

        def prepare(self, c, t):
            prepared = super().prepare(c, t)
            assert (
                sentinel not in prepared.request.model_dump_json()
                and sentinel not in prepared.memory.text
            )
            return prepared

    a, _ = run_dialogues(repo, original, port_factory=SpyPorts)
    b, _ = run_dialogues(repo, altered, port_factory=SpyPorts)
    assert [r["actual_turn"]["result"]["answer"] for r in a] == [
        r["actual_turn"]["result"]["answer"] for r in b
    ]
    assert a[0]["behavior_pass"] and not b[0]["behavior_pass"]


def test_cli_rejects_raw_output_in_public_tree_before_loading_database():
    from finrag.core.config import ROOT
    from finrag.evaluation.conversations import main

    with pytest.raises(SystemExit) as stopped:
        main(["--output", str(ROOT / "reports/public/must-not-contain-raw-turns")])
    assert stopped.value.code == 2
    assert not (ROOT / "reports/public/must-not-contain-raw-turns").exists()
