"""The paid evaluation entry point has deterministic, provider-free test seams."""

import pytest

from finrag.evaluation.conversation_live import run_dialogue, runtime_schedule, verify_schedule
from finrag.evaluation.conversation_stages import (
    gap_locations,
    inspect_turn,
    retrieval_observations,
    score_reviews,
)
from finrag.evaluation.rubric import DIMENSIONS


def test_scope_runner_only_propagates_actual_delivered_intent():
    dialogue = {
        "dialogue_id": "T",
        "as_of": "2026-11-18",
        "turns": [
            {"turn_id": "T1", "message": "Look up ACME total revenue"},
            {"turn_id": "T2", "message": "Now examine cash flow"},
            {"turn_id": "T3", "message": "Convert it to billions"},
        ],
    }
    seen = []

    def run(turn, prepared):
        seen.append(prepared.planning_context)
        return (
            {
                "agent": {"outcome": "answered" if turn.id == "T1" else "invalid_result"},
                "generation": {"answer": "The actual first response" if turn.id == "T1" else ""},
                "conversation_resolution": {
                    "intent": {
                        "question": turn.input.raw_message,
                        "tickers": ["ACME"] if turn.id == "T1" else ["FICTION"],
                    }
                },
            },
            True,
        )

    assert run_dialogue(dialogue, run)
    assert not seen[0].recent_users
    assert seen[1].latest_focus_turn_id == "T1"
    assert seen[2].latest_focus_turn_id == "T1"
    assert [t.turn_id for t in seen[2].recent_users] == ["T1", "T2"]
    assert "FICTION" not in seen[2].model_dump_json()


def test_live_driver_commits_explicit_comparison_past_recent_window():
    dialogue = {
        "dialogue_id": "T",
        "as_of": "2026-11-18",
        "turns": [
            {
                "turn_id": "a",
                "message": "Use QUILL Parts operating income for FY2023 as reported as the baseline.",
            },
            {"turn_id": "b", "message": "How much revenue?"},
            {"turn_id": "c", "message": "What about cash?"},
            {"turn_id": "d", "message": "Compare with the saved benchmark."},
        ],
    }
    definition = {
        "ticker": "QUILL",
        "business_scope": "Parts",
        "metric": "operating income",
        "presentation": "reported",
        "base_fiscal_year": 2023,
    }

    def run(turn, prepared):
        if turn.id == "d":
            context = prepared.planning_context
            assert "a" not in [x.turn_id for x in context.recent_users]
            assert context.comparison_status == "available"
            assert context.comparison.confirmed_in_turn_id == "a"
            assert context.comparison.basis.metric == "operating income"
        trace = {"agent": {"outcome": "answered"}, "generation": {"answer": "Delivered"}}
        if turn.id == "a":
            trace.update(
                comparison_definition=definition,
                conversation_resolution={
                    "intent": {
                        "question": turn.input.raw_message,
                        "tickers": ["QUILL"],
                        "fact_years": [2023],
                        "business_scope": "Parts",
                        "metric": "operating income",
                    }
                },
            )
        return trace, True

    assert run_dialogue(dialogue, run)


def test_full_schedule_has_two_distinct_controls_and_no_initial_baseline():
    _, dialogues = runtime_schedule()
    assert sum(len(d["turns"]) for d in dialogues if not d.get("setup_user")) == 49
    slots = verify_schedule(dialogues)
    assert len(slots) == 51 and len({slot["turn"] for slot in slots}) == 51
    slots = {slot["turn"]: slot for slot in slots}
    assert slots["S01.T13"]["comparison_status"] == "missing"
    assert slots["CTRL-missing-baseline"]["comparison_status"] == "missing"


def test_stage_gaps_and_unattempted_are_not_counted_as_success():
    g = {
        "candidate": {"value": 0.5, "missing_groups": [0]},
        "shortlist": {"value": 0.5, "missing_groups": [0]},
        "context": {"value": 0, "missing_groups": [0, 1]},
    }
    assert gap_locations(["A", "B"], g) == {"A": "candidate", "B": "context"}
    turn = {"turn_id": "D.T1", "message": "Check the fiscal year"}
    label = {
        "expected_outcome": "answer",
        "source_ids": [],
        "depends_on_turn_ids": [],
    }
    row, packet = inspect_turn(turn, label, {}, None, "rubric-hash")
    assert row["outcome"] == "not_attempted" and row["reference_gap_locations"] is None
    assert packet["trace_sha256"] is None and not packet["actual_response"]


def test_review_checks_saved_answer_excerpt_and_preserves_planned_denominator():
    packet = {
        "turn_id": "D1.T01",
        "packet_sha256": "matched",
        "actual_response": "Fiscal 2025 revenue",
        "runtime_evidence": [],
        "reference_and_criteria": {"numeric_checks": []},
    }
    verdict = {
        "turn_id": "D1.T01",
        "packet_sha256": "matched",
        "strict_pass": False,
        "material_error": False,
        "reason": "Missing amount",
        "dimensions": {
            name: {"score": 3, "reason": "Reviewed", "answer_quote": "Fiscal 2025"}
            for name in DIMENSIONS
        },
        "numeric_checks": [],
    }
    planned = [packet, {**packet, "turn_id": "D1.T02", "actual_response": ""}]
    score = score_reviews(planned, [verdict])
    assert score["confirmed_strict_pass_lower_bound"]["denominator"] == 2
    assert score["scored_dimensions"]["completeness"] == {"mean": 3, "n": 1}
    verdict["dimensions"]["truthfulness"]["answer_quote"] = "Fiscal 2026"
    with pytest.raises(ValueError, match="conversation_answer_excerpt_not_found"):
        score_reviews(planned, [verdict])


def test_retrieval_stage_evidence_is_preserved_when_context_fails():
    row = {"chunk": {"id": "c1", "document_id": "d1", "spans": []}}
    trace = {
        "search_records": [{"hits": [row]}, {"hits": [row]}],
        "stages": [
            {"name": "fusion", "outputs": {"ranked_hits": [row]}},
            {"name": "rerank", "status": "error"},
        ],
    }
    projected = retrieval_observations(trace)
    assert projected["retrieval"] == {"candidate_hits": [row], "ranked_hits": [row]}
    assert "runtime_evidence" not in projected
    assert "retrieval" not in trace
