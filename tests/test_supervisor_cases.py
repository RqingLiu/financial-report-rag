"""Reference integrity without loading raw annual reports or invoking providers."""

import copy
import json
import runpy
from collections import Counter
from decimal import Decimal

import pytest

from finrag.core.config import ROOT
from finrag.core.files import digest, read_jsonl
from finrag.evaluation.conversation_live import runtime_schedule
from finrag.evaluation.supervisor_cases import (
    DATASET,
    bound_operand,
    reference_result,
    verify_extension,
    verify_frozen_inputs,
)


@pytest.mark.parametrize("fault", ["duplicate", "timing", "mode", "promotion", "citation", "need", "status", "control"])
def test_public_supervisor_receipt_rejects_damaged_or_misleading_evidence(fault):
    verify = runpy.run_path(str(ROOT / "scripts/verify_public_evidence.py"))["verify_retired_supervisor"]
    receipt = json.loads((ROOT / "reports/public/supervisor-development-17.json").read_bytes())
    verify(receipt)
    arm = receipt["arms"]["grouped-recheck"]
    section = receipt["delivery_audit"][0]
    if fault == "duplicate":
        arm["turns"][1] = arm["turns"][0]
    elif fault == "timing":
        arm["totals"]["model_stage"]["plan"]["seconds"] += 1
    elif fault == "mode":
        arm["mode"] = "original_live"
    elif fault == "promotion":
        receipt["historical_replay"]["independent_eligible"] = True
    elif fault == "citation":
        section["cited_ids"][0].clear()
    elif fault == "need":
        section["paragraphs"][0].pop()
    elif fault == "status":
        section["statuses"][section["requested"][0]] = "unchecked"
    elif fault == "control":
        section["controls"]["unrelated_statement"] = "blocked"
    with pytest.raises(AssertionError):
        verify(receipt)


def confirmation(name="confirmation"):
    folder = DATASET / name
    manifest = json.loads((folder / "manifest.json").read_bytes())
    for filename, signature in manifest["file_sha256"].items():
        assert digest((folder / filename).read_bytes()) == signature
    _, inputs = runtime_schedule(folder)
    cases = {g["dialogue_id"]: g for g in inputs}
    labels = {g["dialogue_id"]: g for g in read_jsonl(folder / "labels.jsonl")}
    return folder, manifest, cases, labels


@pytest.mark.parametrize(("name", "checks", "blocks"), [
    ("confirmation", 20, 21), ("crosscheck", 18, 23), ("transfer", 19, 25),
    ("replication", 19, 18), ("generalization", 19, 21), ("qualification", 19, 28), ("validation", 19, 26),
])
def test_confirmation_is_balanced_and_keeps_references_out_of_inputs(name, checks, blocks):
    if name == "validation" and not (DATASET / name).exists():
        pytest.skip("private validation panel is excluded from the public checkout")
    folder, manifest, cases, labels = confirmation(name)
    verify_extension(folder, manifest, cases, labels)
    assert len(cases) == 11 and cases.keys() == labels.keys()
    sources = {s["id"]: s for s in read_jsonl(folder / "source_catalog.jsonl")}
    routes = Counter()
    boundaries = numeric = 0
    for key, group in cases.items():
        for item, expected in zip(group["turns"], labels[key]["turns"], strict=True):
            assert set(item) == {"turn_id", "message"} and item["turn_id"] == expected["turn_id"]
            assert all(sources[r]["filed_at"] <= expected["expected_as_of"] for r in expected["source_ids"])
            if expected["expected_outcome"] == "insufficient_evidence":
                boundaries += 1
            else:
                routes[expected["expected_route"]] += 1
            for check in expected["numeric_checks"]:
                values = tuple(Decimal(x["value"]) for x in check["inputs"])
                result = reference_result(check["operation"], values)
                assert abs(result - Decimal(check["expected"])) <= Decimal(check["absolute_tolerance"])
                numeric += 1
    assert routes == {"data": 5, "research": 5, "mixed": 5}
    assert (boundaries, numeric, len(sources)) == (2, checks, blocks)


def test_confirmation_rejects_reworded_punctuation_and_changed_sibling_manifest():
    folder, manifest, cases, labels = confirmation()
    sibling = next(iter(manifest["prior_suite_sha256"]))
    original = runtime_schedule(DATASET / sibling)[1][0]["turns"][0]["message"]
    edited = copy.deepcopy(cases)
    next(iter(edited.values()))["turns"][0]["message"] = " " + original.swapcase() + "！"
    with pytest.raises(ValueError, match="reuses_prompt"):
        verify_extension(folder, manifest, edited, labels)
    manifest["prior_suite_sha256"][sibling] = "0" * 64
    with pytest.raises(ValueError, match="manifest_mismatch"):
        verify_extension(folder, manifest, cases, labels)


def test_prior_development_prompts_remain_separate():
    _, manifest, cases, _ = confirmation("qualification")
    verify_frozen_inputs(manifest, cases)
    prompt = runtime_schedule()[1][0]["turns"][0]["message"]
    next(iter(cases.values()))["turns"][0]["message"] = prompt + "?"
    with pytest.raises(ValueError, match="reuses_frozen"):
        verify_frozen_inputs(manifest, cases)
    with pytest.raises(ValueError, match="schedule_changed"):
        verify_frozen_inputs(dict(manifest, frozen_input_sha256="x"), cases)


def test_bound_operand_requires_unambiguous_row_period_and_sign():
    operand = {"row": "Costs", "period": "2023", "sign": "reported"}
    header = "Year ended | 2024 | 2023 | 2022\n"
    row = "Costs | $ | 123 | (1,002) | 54\n"
    assert bound_operand(operand, header + row) == -1002
    outflow = dict(operand, sign="outflow_magnitude")
    assert bound_operand(outflow, header + row) == 1002
    with pytest.raises(ValueError, match="outflow"):
        bound_operand(dict(outflow, period="2024"), header + row)
    for source in (header + row * 2, header * 2 + row, header + row.replace("123", ""),
                   header.replace("2024", "2023") + row, header + row.replace("(1,002)", "—")):
        with pytest.raises(ValueError):
            bound_operand(operand, source)
    literal = "total of $ 2.6 billion"
    assert bound_operand({"literal": literal}, literal) == Decimal("2.6")
    for excerpt in (literal * 2, "$ (2.6)", "-$2.6"):
        with pytest.raises(ValueError):
            bound_operand({"literal": literal if excerpt == literal * 2 else excerpt}, excerpt)


def test_public_qualification_preserves_pairs_and_penalizes_missing_delivery():
    import csv

    verify = runpy.run_path(str(ROOT / "scripts/verify_public_evidence.py"))
    with (ROOT / "reports/public/supervisor-qualification.csv").open() as file:
        rows = list(csv.DictReader(file))
    summarize = verify["qualification_rows"]
    expected = list(summarize(rows))
    assert verify["verify_qualification"]() == len(expected) == 7
    clarification = next(r for r in rows if r["cohort"] == "independent"
                         and r["arm"] == "candidate" and r["outcome"] == "clarification_required")
    clarification["grades"] = "55555"
    assert list(summarize(rows)) == expected
    clarification["strict"] = "1"
    with pytest.raises(AssertionError):
        list(summarize(rows))
    clarification["strict"] = "0"
    rows[-1]["id"] = "unpaired"
    with pytest.raises(AssertionError):
        list(summarize(rows))
