"""Offline quality safeguards using synthetic receipts only."""

import json

import pytest

from finrag.core.files import digest, read_jsonl
from finrag.evaluation import cohorts, quality


def test_inventory_detects_year_substitutions_and_normalization():
    before = ["ＡＢＣ FY23：收入？", "Explain operating changes between FY2024 and FY2025"]
    after = ["abc fy23 收入", "Explain operating changes between FY2023 and FY2024"]
    assert cohorts.collisions(before, after) == {"exact": 1, "near": 1}
    assert cohorts.collisions(["为何"], ["增长"]) == {"exact": 0, "near": 0}


def test_seal_reports_only_counts_and_fails_closed(tmp_path):
    inputs = {"dialogue_id": "D41", "turns": [{"turn_id": "D41.T01", "message": "private sample"}]}
    files = {"inputs.jsonl": inputs, "labels.jsonl": {"family": "private family"}, "source_catalog.jsonl": {}}
    hashes = {}
    for name, obj in files.items():
        (tmp_path / name).write_text(json.dumps(obj))
        hashes[name] = digest((tmp_path / name).read_bytes())
    (tmp_path / "manifest.json").write_text(json.dumps({"file_sha256": hashes}))
    result = cohorts.inspect_seal(tmp_path, cohorts.dialogue_rows(tmp_path))
    assert result["status"] == "quarantine" and result["families"] == 1
    assert "private" not in json.dumps(result)
    (tmp_path / "inputs.jsonl").write_text("private")
    with pytest.raises(ValueError, match="sealed_integrity_check_failed"):
        cohorts.inspect_seal(tmp_path, {})


def test_development_is_input_only_and_dialogue_disjoint():
    _, groups = quality.runtime_schedule(cohorts.DEVELOPMENT)
    assert len(groups) == 12
    assert sum(len(g["turns"]) for g in groups) == 40
    data = read_jsonl(cohorts.DEVELOPMENT / "labels.jsonl")
    assert all(g["split"] == "development" for g in data)
    assert all(set(t) == {"turn_id", "message"} for g in groups for t in g["turns"])
    assert quality.policy()["routes"] == list(quality.ROUTES)
    assert cohorts.review_sheet() == (cohorts.DEVELOPMENT / "review.zh-CN.md").read_text()


def row(key, route, points=100, ok=True):
    return {"id": key, "route": route, "dialogue": key.split(".")[0], "strict": ok,
            "delivered": ok, "checks": int(route == "data"), "correct": int(ok and route == "data"),
            "points": [points] * 5}


def test_missing_turn_zero_and_macro_prevents_majority_masking():
    results = [row("A.1", "data"), row("A.2", "data", ok=False), row("B", "research"),
               row("C", "mixed"), row("D", "control")]
    r = quality.summarize(results)
    assert r["by_turn"]["truthfulness"] == 75
    assert r["route_macro"]["truthfulness"] == pytest.approx(250 / 3)
    assert r["delivered_only"]["truthfulness"] == 100
    assert r["numeric"]["rate"] == 0.5 and r["boundary"]["total"] == 1
    assert r["dialogues"]["pass"] == 3 and r["strict"]["pass"] == 4
    assert not quality.gates(r, {})["sample"]
    assert quality.summarize(results[:2])["route_macro"] is None
    with pytest.raises(ValueError, match="duplicate"):
        quality.summarize(results + results)


def test_thresholds_strict_and_no_automatic_release():
    rows = [row(f"{route}.{i}", route, 80) for route in quality.ROUTES for i in range(12)]
    rows += [row(f"ctrl{i}", "control") for i in range(4)]
    assert not quality.gates(quality.summarize(rows), {})["dimensions"]
    for r in rows:
        r["points"] = [100] * 5
    assert all(quality.gates(quality.summarize(rows), {}).values())
    for reason in ("material", "unbound_reference", "cutoff"):
        assert not all(quality.gates(quality.summarize(rows), {reason: 1}).values())


def drafts():
    items, reviews = [], []
    for n, route in enumerate(["data", "research", "mixed", "control"]):
        control = route == "control"
        label = {"expected_route": route, "expected_outcome": "clarify" if control else "answer",
                 "expected_as_of": "2025-03-02", "depends_on_turn_ids": [],
                 "numeric_checks": [{"inputs": []}] if route == "data" else []}
        p = {"turn_id": str(n), "packet_sha256": str(n), "reference_and_criteria": label,
             "reference_spans": [], "actual_response": "", "actual_outcome": None, "error": "missing_receipt",
             "cutoff": None, "runtime_evidence": [], "financial_values": []}
        v = quality.template(p)
        v.update(strict_pass=False, material_error=False, reason="no receipt",
                 numeric_checks=["missing"] * len(label["numeric_checks"]))
        for item in [*v["dimensions"].values(), *v["components"].values()]:
            item["reason"] = "not observed"
        items.append(p)
        reviews.append(v)
    return items, reviews


def test_unknowns_are_not_passes_and_reviews_cannot_be_dropped():
    items, reviews = drafts()
    result = quality.evaluate(items, reviews, [])
    assert result["promotion"] == "not_assessed"
    assert result["components"]["join"]["unknown"] == 1
    assert result["research_block_recall"]["context"]["mean"] is None
    assert result["delivery"]["total"] == 3 and result["delivery"]["pass"] == 0
    assert result["numeric"]["rate"] == 0
    with pytest.raises(ValueError, match="incomplete_review"):
        quality.evaluate(items, reviews[:-1], [])
    reviews[0]["components"]["data"]["pass"] = True
    with pytest.raises(ValueError, match="unobserved"):
        quality.evaluate(items, reviews, [])


def test_component_eligibility_and_hash_validation():
    items, reviews = drafts()
    reviews[1]["components"].pop("research")
    with pytest.raises(ValueError, match="denominator"):
        quality.evaluate(items, reviews, [])
    items, reviews = drafts()
    reviews[0]["policy_sha256"] = "other"
    with pytest.raises(ValueError, match="stale_evaluation_policy"):
        quality.evaluate(items, reviews, [])


def test_one_weak_route_cannot_hide_in_global_average():
    rows = [row(f"{name}.{i}", name, 80 if name == "mixed" else 100)
            for name in quality.ROUTES for i in range(12)]
    rows.extend(row(f"control{i}", "control") for i in range(4))
    result = quality.gates(quality.summarize(rows), {})
    assert result["dimensions"] and not result["weakest_route"]


def test_retrieval_recall_keeps_only_narrative_targets_and_preserves_unknowns():
    packet = {
        "reference_and_criteria": {"expected_route": "mixed", "expected_outcome": "answer",
                                  "numeric_checks": [{"inputs": [{"source_id": "table"}]}]},
        "reference_spans": [{"id": "table"}, {"id": "reason", "text": "abc", "document_id": "d",
                            "block_id": "b", "start": 10, "end": 13}],
    }
    trace = {"runtime_evidence": [{"document_id": "d", "source_spans": [
        {"block_id": "b", "start": 10, "end": 13}
    ]}]}
    obs = quality.observations(packet, trace)
    assert obs["context"] == 1 and obs["candidate"] is None
    trace["runtime_evidence"][0]["source_spans"][0]["end"] = 12
    assert quality.observations(packet, trace)["context"] == 0


def test_unnecessary_clarification_scores_zero_even_when_reviewer_gives_credit():
    items, reviews = drafts()
    items[0].update(actual_response="Which year?", actual_outcome="clarification_required",
                    error=None, cutoff="2025-03-02")
    for dim in reviews[0]["dimensions"].values():
        dim.update(score=5, answer_quote="Which year?")
    summary = quality.evaluate(items, reviews, [])
    assert summary["records"][0]["points"] == [0] * 5
    assert summary["by_route"]["data"]["truthfulness"] == 0
    assert not summary["development_thresholds_met"]


@pytest.mark.parametrize("changed", [
    "inputs.jsonl", "labels.jsonl", "source_catalog.jsonl", "review.zh-CN.md", "manifest.json",
    "evaluation_policy.json", "whole_answer_rubric.json",
])
def test_development_freeze_rejects_drift(tmp_path, changed):
    from shutil import copy2

    for file in cohorts.DEVELOPMENT.iterdir():
        if file.is_file():
            copy2(file, tmp_path / file.name)
    policy = tmp_path / cohorts.POLICY.name
    rubric = tmp_path / quality.RUBRIC.name
    copy2(cohorts.POLICY, policy)
    copy2(quality.RUBRIC, rubric)
    quality.verify_freeze(tmp_path, policy, rubric)
    file = tmp_path / changed
    file.write_bytes(file.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="frozen_development_artifact_changed"):
        quality.verify_freeze(tmp_path, policy, rubric)


def test_delivery_cohort_is_separate_from_frozen_question_scores():
    summary = quality.summarize([
        row("X", "data", 80), row("Y", "data", ok=False), row("Z", "research", ok=False),
        row("W", "mixed"), row("V", "control"),
    ])
    assert summary["non_delivery"]["rate"] == 0.5
    assert summary["delivery_by_route"]["data"]["rate"] == 0.5
    assert summary["delivered_by_route"]["research"] is None
    assert summary["delivered_by_route"]["data"]["truthfulness"] == 80
    assert summary["delivered_only"]["truthfulness"] == 90
    assert summary["by_route"]["data"]["truthfulness"] == 40
