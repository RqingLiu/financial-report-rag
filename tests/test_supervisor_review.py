"""Synthetic checks only. No acceptance prompts pass through the application."""

from copy import deepcopy

import pytest

from finrag.evaluation import supervisor_review as review
from finrag.evaluation.rubric import DIMENSIONS


def receipt(key, arm="single"):
    run = arm + key
    return {
        "id": key,
        "wall": 1.0,
        "usd": "0.01",
        "turn": {
            "conversation_id": run,
            "id": key,
            "sequence": 1,
            "status": "completed",
            "input": {"expected_revision": 0, "raw_message": "question"},
            "result": {
                "answer": "final",
                "outcome": "answered",
                "disclosure_as_of": "2025-01-01",
                "billing_unknown": False,
                "usage": {"paid_known_usd": "0.01", "paid_unresolved_usd": "0"},
            },
        },
        "trace": {
            "inputs": {"turn_id": key, "raw_message": "question", "conversation_id": run},
            "generation": {"answer": "draft"},
            "stages": [],
            "run_id": run,
        },
    }


def sample(key, route, score=5):
    delivery = review.committed(receipt(key), {"message": "question", "turn_id": key}, 1)
    control = route == "control"
    if not control:
        delivery["actual_response"] += " [E1]"
        delivery["runtime_evidence"] = [
            {
                "citation": "E1",
                "text": "filing excerpt",
                "filed_at": "2024-11-30",
                "source_url": "https://www.sec.gov/filing.htm",
            }
        ]
    label = {
        "expected_outcome": "insufficient_evidence" if control else "answer",
        "expected_route": route,
        "expected_as_of": "2025-01-01",
        "numeric_checks": [{}] if route == "data" else [],
    }
    packet = {"turn_id": key, "packet_sha256": key, "reference_and_criteria": label, **delivery}
    verdict = {
        "turn_id": key,
        "packet_sha256": key,
        "strict_pass": True,
        "material_error": False,
        "reason": "reviewed",
        "numeric_checks": ["correct"] if route == "data" else [],
        "dimensions": {
            name: {"score": score, "answer_quote": "final", "reason": "reviewed"}
            for name in DIMENSIONS
        },
    }
    return packet, verdict


def test_committed_binds_trace_revision_and_final_answer():
    row = receipt("k")
    item = {"turn_id": "k", "message": "question"}
    assert review.committed(row, item, 1)["actual_response"] == "final"
    with pytest.raises(ValueError, match="identity"):
        review.committed(row, item, 2)
    row["trace"]["inputs"]["conversation_id"] = "foreign"
    with pytest.raises(ValueError, match="identity"):
        review.committed(row, item, 1)


def panel(score=5):
    return zip(
        *(sample(str(i), k, score) for i, k in enumerate(("data", "research", "mixed", "control"))),
        strict=True,
    )


def test_failures_score_zero_and_reviewer_cannot_ignore_a_turn():
    rows, votes = panel()
    with pytest.raises(ValueError, match="incomplete_review"):
        review.reviewed(rows, votes[:-1])
    rows[0].update(error="timeout")
    votes[0]["strict_pass"] = False
    with pytest.raises(ValueError, match="numeric_credit"):
        review.reviewed(rows, votes)
    votes[0]["numeric_checks"] = ["missing"]
    score = review.reviewed(rows, votes)
    assert score["dimensions"]["clarity"] == pytest.approx(200 / 3)
    assert score["numbers"] == {"missing": 1}
    assert score["failures"] == {"delivery": 1}


def test_numbers_and_evidence_dates_constrain_strict_credit():
    rows, votes = panel()
    votes[0]["numeric_checks"] = ["wrong_scope"]
    with pytest.raises(ValueError, match="unsupported_strict"):
        review.reviewed(rows, votes)
    votes[0]["numeric_checks"] = ["correct"]
    rows[0]["financial_values"] = [{"operands": [{"filed": "2025-01-02"}]}]
    with pytest.raises(ValueError, match="unsupported_strict"):
        review.reviewed(rows, votes)
    rows[0]["financial_values"] = []
    votes[1]["dimensions"]["truthfulness"]["score"] = None
    with pytest.raises(ValueError, match="unscored"):
        review.reviewed(rows, votes)


def cohort(monkeypatch):
    rows, _ = panel()
    monkeypatch.setattr(review, "packets", lambda *_: rows)
    arms, ledger = {}, []
    for name in ("single", "released", "candidate"):
        _, votes = panel(5 if name == "candidate" else 4)
        records = [receipt(x["turn_id"], name) for x in rows]
        arms[name] = {
            "receipts": records,
            "verdicts": votes,
            "conditions": dict.fromkeys(
                ("cache", "model", "publication", "retrieval", "limits"), "matched"
            ),
        }
        for row in records:
            key = row["trace"]["run_id"]
            ledger.extend(
                [
                    {"event": "reserve", "run_id": key, "id": key, "provider": "test"},
                    {
                        "event": "settle",
                        "id": key,
                        "amount_usd": "0.01",
                        "usage": {"total_tokens": 10},
                    },
                ]
            )
    return arms, ledger


def test_gates_require_strict_improvement_and_matched_resources(monkeypatch):
    arms, ledger = cohort(monkeypatch)
    assert review.compare_panel(None, arms, ledger)["panel_gates_passed"]
    modified = deepcopy(arms)
    for v in modified["candidate"]["verdicts"]:
        for name in DIMENSIONS[:3]:
            v["dimensions"][name]["score"] = 4
    checks = review.compare_panel(None, modified, ledger)["checks"]
    assert (
        not checks["gain_vs_single"]
        and not checks["gain_vs_released"]
        and not checks["truthfulness"]
    )
    arms["candidate"]["receipts"][0]["wall"] = 1.21
    ledger[-1]["usage"]["total_tokens"] = 19
    result = review.compare_panel(None, arms, ledger)
    assert not result["checks"]["p95"] and not result["checks"]["tokens"]
    assert not result["panel_gates_passed"]


def test_unsettled_and_unmatched_runs_cannot_qualify(monkeypatch):
    arms, ledger = cohort(monkeypatch)
    with pytest.raises(ValueError, match="unsettled"):
        review.compare_panel(None, arms, ledger[:-1])
    arms["candidate"]["conditions"]["cache"] = "different"
    with pytest.raises(ValueError, match="unmatched"):
        review.compare_panel(None, arms, ledger)
    arms["candidate"]["conditions"]["cache"] = "matched"
    arms["candidate"]["receipts"][0]["wall"] = float("nan")
    with pytest.raises(ValueError, match="wall_time"):
        review.compare_panel(None, arms, ledger)


def test_unneeded_clarification_is_not_a_delivery_even_with_text():
    rows, votes = panel()
    rows[1]["actual_outcome"] = "clarification_required"
    rows[2]["actual_outcome"] = "partial_answer"
    rows[3]["actual_outcome"] = "clarification_required"
    rows[3]["reference_and_criteria"]["expected_outcome"] = "clarify"
    with pytest.raises(ValueError, match="unsupported_strict_pass"):
        review.reviewed(rows, votes)
    votes[1]["strict_pass"] = False
    score = review.reviewed(rows, votes)
    assert score["failures"] == {"delivery": 1}
    assert score["strict"]["control"] == 1
    assert score["strata"]["research"]["truthfulness"] == 0
    assert score["strata"]["mixed"]["clarity"] == 100


def test_reference_check_uses_delivered_text_and_committed_turn_only():
    rows, votes = panel()
    data, research, mixed, boundary = rows
    url = "https://www.sec.gov/statement.htm"
    data.update(
        actual_response=f"final [amount]({url}#f-1)",
        runtime_evidence=[],
        financial_values=[
            {"operands": [{"source_url": url, "anchor": "f-1", "filed": "2024-11-30"}]}
        ],
    )
    assert not review.reviewed(rows, votes)["failures"]
    data["actual_response"] = f"final [amount]({url}#f-11)"
    research["actual_response"] = "final"
    mixed["actual_response"] += " [E99]"
    result = review.reviewed(rows, votes)
    assert result["failures"] == {"unbound_reference": 2, "missing_reference": 1}
    assert result["strict"] == {"control": 1}
    assert result["dimensions"]["truthfulness"] == 100
    boundary["actual_response"] += " [E1]"
    assert review.reviewed(rows, votes)["failures"]["unbound_reference"] == 3


def test_duplicate_or_empty_sources_and_blank_grading_excerpts():
    rows, votes = panel()
    row = rows[1]
    row["runtime_evidence"] *= 2
    assert review.reference_failure(row, required=True) == "unbound_reference"
    row["runtime_evidence"].pop()
    row["runtime_evidence"][0]["text"] = " "
    assert review.reference_failure(row, required=True) == "unbound_reference"
    finding = votes[1]["dimensions"]["truthfulness"]
    finding["answer_quote"] = " "
    with pytest.raises(ValueError, match="answer_excerpt"):
        review.reviewed(rows, votes)
    finding.update(answer_quote="final", source_excerpts=[{"citation": "E1", "quote": " "}])
    with pytest.raises(ValueError, match="citation_excerpt"):
        review.reviewed(rows, votes)


@pytest.mark.parametrize(
    "outcome", ["budget_exhausted", "invalid_result", "clarification_required"]
)
def test_control_cannot_pass_on_a_generic_fallback(outcome):
    rows, votes = panel()
    rows[-1]["actual_outcome"] = outcome
    with pytest.raises(ValueError, match="unsupported_strict_pass"):
        review.reviewed(rows, votes)
    votes[-1]["strict_pass"] = False
    assert review.reviewed(rows, votes)["failures"] == {"delivery": 1, "boundary": 1}
