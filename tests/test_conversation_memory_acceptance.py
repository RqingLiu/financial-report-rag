import json
from decimal import Decimal

import pytest

from finrag.agent.state import BaselineRegistry
from finrag.core.config import ROOT
from finrag.core.files import read_jsonl
from finrag.evaluation import conversation_memory_acceptance
from finrag.evaluation.conversation_memory_acceptance import (
    DATASET,
    RUBRIC,
    assess,
    baseline_transition,
    compare_pair,
    numeric_diagnostic,
    review_material,
)
from finrag.evaluation.conversation_memory_run import run_pair, verified_publications
from finrag.evaluation.rubric import DIMENSIONS, PROMPT_VERSION, rubric_hash
from finrag.providers.llm import Budget, budget_scope


def observation(turn_id, **overrides):
    message = next(
        t["message"] for dialogue in read_jsonl(DATASET / "inputs.jsonl")
        for t in dialogue["turns"] if t["turn_id"] == turn_id
    )
    return {
        "turn_id": turn_id, "query": message, "outcome": "answered", "as_of": "2026-03-01",
        "answer": "5,003 USD million [E1]", "source_turn_ids": [],
        "baseline_before": {}, "baseline_after": {},
        "evidence": [{
            "citation": "E1", "document_id": "MU_FY2025",
            "filed_at": "2025-10-03", "text": "Research and development",
        }],
        **overrides,
    }


def test_continuation_skips_started_dialogue_and_preserves_original_billing_hold(tmp_path, monkeypatch):
    schedule = conversation_memory_acceptance.runtime_inputs(DATASET)
    scope, cap = "original-scope", Decimal("0.65")
    budget = Budget(tmp_path / "ledger.jsonl", stop_usd="0.70")
    with budget_scope(scope, cap):
        budget.reserve("0.10", "deepseek", "uncertain")
        before = budget.snapshot()
    started = []

    def observe(arm, dialogues):
        started.append((arm, dialogues[0]["dialogue_id"]))
        for turn in dialogues[0]["turns"]:
            request_id = budget.reserve("0.01", "deepseek", "new_turn")
            budget.settle(request_id, "0.01", {"fixture": True})
            yield {
                "id": turn["turn_id"], "trace": {"status": "ok"},
                "turn": {"result": {"outcome": "answered", "billing_unknown": False}},
            }

    monkeypatch.setattr(conversation_memory_acceptance, "observe_schedule", observe)
    monkeypatch.setattr(conversation_memory_acceptance, "capture_observations", lambda _, rows: rows)
    output = tmp_path / "continuation"
    report = run_pair(
        schedule, {"window": "window", "summary": "summary"}, budget, cap, output, dict,
        {"continuation": {"excluded_dialogues": [schedule[0]["dialogue_id"]]}},
        fixture=True, previous={"scope": scope, "budget_after": before},
    )
    assert report["status"] == "partial"
    assert report["scope"] == scope
    assert started[:2] == [("summary", schedule[1]["dialogue_id"]), ("window", schedule[1]["dialogue_id"])]
    assert all(dialogue != schedule[0]["dialogue_id"] for _, dialogue in started)
    after = report["budget_after"]
    assert after["unresolved_requests"] == before["unresolved_requests"]
    assert after["batch"]["known_usd"] == "0.36"
    assert after["batch"]["unresolved_usd"] == "0.10"


def test_unattempted_turns_count_and_stale_reviews_are_rejected():
    row = observation("H01.T01")
    manifest, packets = review_material(DATASET, [row])
    packet = packets[0][3]
    rubric = json.loads(RUBRIC.read_text())
    review = {
        "id": packet["id"], "packet_hash": packet["packet_hash"],
        "behavior_correct": True, "reason": "Fixture with the required total.",
        "answer_quote": row["answer"], "material_error": False,
        "number": {
            "mapping": "aligned", "quote": row["answer"], "literal": "5,003", "unit": "USD_million",
        },
        "quality": {
            "id": packet["id"], "packet_hash": packet["packet_hash"],
            "rubric_hash": rubric_hash(rubric), "prompt_version": PROMPT_VERSION,
            "judge_method": "synthetic unit test",
            "dimensions": [{
                "id": key, "score": 5, "reason": "Fixture score.",
                "answer_quotes": [row["answer"]], "source_excerpts": [],
            } for key in DIMENSIONS],
        },
    }
    report = assess(manifest, packets, [review], rubric, mode="live_candidate")
    assert set(report["dimensions_out_of_100"].values()) == {round(100 / 22, 2)}
    assert report["behavior"]["answer"] == {"passed": 1, "total": 22, "rate": 1 / 22}
    assert report["behavior"]["control"]["total"] == 2
    assert not report["release_ready"]
    _, changed = review_material(DATASET, [dict(row, answer="An amended answer [E1]")])
    with pytest.raises(ValueError, match="stale review"):
        assess(manifest, changed, [review], rubric, mode="mock_fixture")


def test_cutoff_uses_catalog_date_and_rejects_attached_wrong_issuer():
    row = observation(
        "H05.T03", outcome="insufficient_evidence", as_of="2025-02-25", evidence=[{
            "citation": "E1", "document_id": "NVDA_FY2025", "filed_at": "2025-02-24",
            "text": "Gross profit",
        }],
    )
    wrong_issuer = observation("H01.T03")
    _, packets = review_material(DATASET, [row, wrong_issuer])
    by_id = {turn: packet for turn, _, _, packet in packets}
    historical = by_id["H05.T03"]
    assert historical["future_evidence"] == ["E1"]
    assert not historical["checks"]["cutoff"]
    assert not historical["checks"]["citations"]
    assert by_id["H01.T03"]["invalid_sources"] == ["E1"]


def test_named_baseline_uses_the_current_turn_pin_without_setting_a_default():
    label = next(
        label for label in read_jsonl(DATASET / "labels.jsonl") if label["turn_id"] == "H03.T01"
    )
    filing = next(
        row for row in read_jsonl(ROOT / "data/sources.jsonl") if row["id"] == "AMD_FY2025"
    )
    sources = {row["source_id"]: row for row in read_jsonl(DATASET / "source_catalog.jsonl")}
    after = BaselineRegistry.model_validate({"entries": {"amd-reference": {
        "id": "amd-reference", "name": "旧参照", "currency": "USD", "confirmed_in_turn_id": "turn-1",
        "basis": {
            "ticker": "AMD", "metric": "Revenue", "business_scope": "consolidated",
            "base_fiscal_year": 2024, "presentation": "reported",
            "source_document_id": filing["id"], "unit": "USD million",
        },
        "source_pin": {
            "document_id": filing["id"], "document_hash": filing["sha256"],
            "publication_id": "published", "chunk_id": "segment-123",
            "spans": [{"block_id": "block", "start": 0, "end": 1}],
        },
    }}})
    documents = {filing["id"]: filing}
    assert baseline_transition(label, BaselineRegistry(), after, sources, documents, "turn-1")
    assert not baseline_transition(label, BaselineRegistry(), after, sources, documents, "turn-2")
    unexpected_default = after.model_copy(update={"defaults": {"default-scope": "amd-reference"}})
    assert not baseline_transition(
        label, BaselineRegistry(), unexpected_default, sources, documents, "turn-1"
    )


def test_expense_magnitude_accepts_the_signed_statement_value_without_ignoring_scope():
    label = {"number_check": {"operator": "abs", "expected_usd_million": "477"}}
    answer = "Interest expense was (477) USD million."
    mapped = {"mapping": "aligned", "quote": answer, "literal": "(477)", "unit": "USD_million"}
    signed = numeric_diagnostic({"number": mapped}, label, answer)
    assert signed["status"] == "correct" and signed["sign_convention"] == "reported_expense"
    wrong_scope = numeric_diagnostic({"number": {**mapped, "mapping": "wrong_scope"}}, label, answer)
    assert wrong_scope["status"] == "material_error"


def test_compare_pair_uses_the_same_run_and_keeps_answer_failures_in_deltas():
    common = {
        "live_run_sha256": "f" * 64, "dataset_files": {"inputs.jsonl": "fixture"},
        "rubric_hash": "same-rubric", "behavior": {"answer": {"total": 2, "passed": 1}},
        "dimensions_out_of_100": dict.fromkeys(DIMENSIONS, 50),
        "latency": {"p50_seconds": 2, "p95_seconds": 3},
        "accounting": {"known_usd": ".03", "provider_calls": 4}, "release_ready": False,
    }
    a = {"turn_id": "H01.T01", "groups": ["answer"], "outcome": "answered",
         "hard_failure": False, "behavior_pass": True, "duration_seconds": 2,
         "quality": {"dimensions": [{"id": axis, "score": 5} for axis in DIMENSIONS]}}
    b = {"turn_id": "H01.T02", "groups": ["answer"], "outcome": "clarification_required",
         "hard_failure": False, "behavior_pass": False, "duration_seconds": 3}
    control = {**common, "arm": "window", "turns": [a, b]}
    improved = {**common, "arm": "summary", "turns": [
        {**b, "turn_id": a["turn_id"], "hard_failure": True},
        {**a, "turn_id": b["turn_id"]},
    ]}
    report = compare_pair(control, improved)
    assert report["summary_behavior_regressions"] == report["summary_new_hard_failures"] == [a["turn_id"]]
    assert set(report["turns"][0]["dimension_deltas_1_to_5"].values()) == {-5}
    assert set(report["turns"][1]["dimension_deltas_1_to_5"].values()) == {5}
    assert not report["summary_passes_release_gate"]
    with pytest.raises(ValueError, match="same reviewed live run"):
        compare_pair(control, {**improved, "live_run_sha256": "a" * 64})
    with pytest.raises(ValueError, match="mismatched paired turns"):
        compare_pair(control, {**improved, "turns": list(reversed(improved["turns"]))})


def test_acceptance_requires_matching_filing_metadata_and_a_populated_publication():
    reference = read_jsonl(DATASET / "source_catalog.jsonl")[0]
    doc_id = reference["document_id"]
    file_receipt = {"document_id": doc_id, "signature": "publication-signature", "chunks": 38}
    snapshot = {"documents": {doc_id: dict(reference)}, "indexed_documents": [file_receipt]}
    assert verified_publications(snapshot, [reference, reference]) == {doc_id}
    with pytest.raises(ValueError, match="absent, unindexed, or differs"):
        verified_publications({**snapshot, "indexed_documents": []}, [reference])
    with pytest.raises(ValueError, match="absent, unindexed, or differs"):
        verified_publications(
            {**snapshot, "indexed_documents": [{**file_receipt, "chunks": 0}]}, [reference],
        )
    mistimed = {**reference, "filed_at": "2000-01-01"}
    with pytest.raises(ValueError, match="absent, unindexed, or differs"):
        verified_publications(snapshot, [mistimed])
