"""Credential-free checks of published evidence arithmetic and first-party Markdown links."""

import json
import re
from collections import Counter
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from statistics import mean
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "reports/public/experiments"


def load(name):
    return json.loads((BASE / f"{name}.json").read_text())


def close(actual, expected):
    assert abs(actual - expected) < 1e-12, (actual, expected)


def verify_baseline41():
    data = json.loads((ROOT / "reports/public/baseline41.json").read_text())
    cases, summary = data["cases"], data["answer_review"]
    assert len(cases) == len({c["id"] for c in cases}) == summary["attempted"] == 41
    assert Counter(c["task_result"] for c in cases) == summary["integrated_task_results"]
    assert sum(c["execution"] == "completed" for c in cases) == summary["generated"] == 38
    facts = sum((Counter(c["fact_statuses"]) for c in cases), Counter())
    numbers = sum((Counter(c["numeric_statuses"]) for c in cases), Counter())
    assert facts == summary["fact_completeness"]["statuses"]
    assert numbers == summary["numeric_required_coverage"]["statuses"]
    fact_points = facts["correct"] + 0.5 * facts["partial"]
    close(fact_points, summary["fact_completeness"]["points"])
    close(fact_points / sum(facts.values()), summary["fact_completeness"]["value"])
    numeric_correct = numbers["correct"] + numbers["correct_rounded"]
    assert numeric_correct == summary["numeric_required_coverage"]["correct"]
    close(numeric_correct / sum(numbers.values()), summary["numeric_required_coverage"]["value"])
    assert sum(c["required_facts"] for c in cases) == sum(facts.values()) == 80
    assert sum(c["required_numbers"] for c in cases) == sum(numbers.values()) == 84
    citation_counts = sum((Counter(c["citation_statuses"]) for c in cases), Counter())
    citations = summary["citation_support_precision"]
    assert citation_counts["supported"] == citations["fully_supported"] == 61
    assert citation_counts["partial"] == citations["partial"] == 4
    close(61 / 65, citations["value"])
    close(61 / 73, summary["citation_required_delivery_coverage"]["value"])
    close(61 / 80, summary["citation_literal_all_fact_coverage"]["value"])
    assert sorted(c["id"] for c in cases if c["material_error"]) == summary["material_error_cases"]
    for dimension, metric in summary["whole_answer_dimensions"].items():
        scores = [c["whole_answer_scores"][dimension] for c in cases if c["whole_answer_scores"]]
        assert len(scores) == 38 and sum(scores) == metric["sum"]
        close(mean(scores), metric["generated_mean"])
        close(sum(scores) / 41, metric["delivery_adjusted_mean"])
    for stage, key in (
        ("candidate", "candidate"),
        ("shortlist", "coarse_top80"),
        ("context", "context"),
    ):
        values = [c["stage_coverage"].get(stage, {}).get("value") for c in cases]
        values = [v for v in values if isinstance(v, (int, float))]
        metric = data["execution"]["stage_metrics"][key]
        assert len(values) == metric["recorded_cases"] == 34
        close(mean(values), metric["macro_over_recorded"])
        close(sum(values) / 37, metric["confirmed_coverage_lower_bound_all_positive"])
    return len(cases)


def verify_candidate_conversation_report(report, expected, labels, controls):
    cases, quality = report["cases"], report["quality"]
    by_id = {case["id"]: case for case in cases}
    assert [case["id"] for case in cases] == expected + controls
    assert report["planned"] == len(cases)
    assert all(by_id[key]["expected_outcome"] == labels[key]["expected_outcome"] for key in expected)
    main = [by_id[key] for key in expected]
    controls = [by_id[key] for key in controls]
    assert all(case["expected_outcome"] == "clarify" for case in controls)
    assert sum(
        case["outcome"] == "clarification_required" and case["strict_pass"] is True
        for case in controls
    ) == quality["clarification_controls_passed"]
    for case in cases:
        assert re.fullmatch(r"[a-f0-9]{64}", case["trace_sha256"])
        assert all(
            type(score) is int and 1 <= score <= 5
            for score in (case["scores_1_to_5"] or {}).values()
            if score is not None
        )
    reviewed = [case for case in main if case["strict_pass"] is not None]
    passed = sum(case["strict_pass"] is True for case in reviewed)
    assert len(main) == quality["main_planned"]
    assert len(reviewed) == quality["main_reviewed"]
    for field, denominator in (
        ("strict_pass_reviewed", len(reviewed)), ("confirmed_strict_pass_lower_bound", len(main)),
    ):
        rate = quality[field]
        assert rate["numerator"] == passed and rate["denominator"] == denominator
        close(passed / denominator, rate["value"])
    assert sorted(case["id"] for case in main if case["material_error"]) == sorted(
        report["material_error_turn_ids"]
    )
    answered = {"answer", "partial_answer"}
    answerable = [case for case in main if case["expected_outcome"] in answered]
    assert len(answerable) == 43
    assert sum(case["outcome"] in {"answered", "partial_answer"} for case in answerable) == (
        quality["answerable_delivered"]
    )
    axes = {"completeness", "truthfulness", "faithfulness", "relevance", "clarity"}
    assert axes == quality["all_answerable_scores_0_to_100"].keys() == quality["scored_dimensions"].keys()
    for dimension in axes:
        values = [(case["scores_1_to_5"] or {}).get(dimension) for case in main]
        scored = [value for value in values if value is not None]
        claim = quality["scored_dimensions"][dimension]
        assert len(scored) == claim["n"]
        close(mean(scored), claim["mean"])
        close(
            20 * mean((case["scores_1_to_5"] or {}).get(dimension) or 0 for case in answerable),
            quality["all_answerable_scores_0_to_100"][dimension],
        )
    numeric = Counter(check for case in main for check in case["numeric_checks"] or [])
    assert numeric == quality["reviewed_numeric_checks"]
    assert sum(len(labels[key]["numeric_checks"]) for key in expected) == quality["required_numbers"]
    expected_boundaries = [case for case in main if case["expected_outcome"] not in answered]
    assert len(expected_boundaries) == quality["insufficiency_expected"]
    assert sum(case["strict_pass"] is True for case in expected_boundaries) == quality["insufficiency_strict_pass"]
    dialogues = {}
    for case in main:
        dialogues.setdefault(case["id"].split(".")[0], []).append(case["strict_pass"] is True)
    assert len(dialogues) == quality["complete_dialogues_planned"]
    assert sum(all(turns) for turns in dialogues.values()) == quality["complete_dialogues_passed"]
    total = Decimal(report["new_cost_usd"])
    assert total == sum(Decimal(case["new_cost_usd"]) for case in cases)
    attempted = []
    planned = []
    for batch in report["batches"]:
        cost = Decimal(batch["known_usd"])
        assert 0 <= cost <= Decimal(batch["cap_usd"]) < Decimal("0.20")
        planned.extend(batch["planned"])
        batch_ids = [turn["turn_id"] for turn in batch["attempted"]]
        assert set(batch_ids) <= set(batch["planned"])
        assert cost == sum(Decimal(by_id[key]["new_cost_usd"]) for key in batch_ids)
        assert all(by_id[turn["turn_id"]]["outcome"] == turn["outcome"] for turn in batch["attempted"])
        attempted.extend(batch_ids)
    assert sorted(planned) == sorted(by_id)
    assert sorted(attempted) == sorted(case["id"] for case in cases if case["outcome"] != "not_attempted")
    assert len(attempted) == report["attempted"]
    return len(cases)


def verify_conversation_reports():
    dataset = ROOT / "data/evaluation/conversation_financial_draft"
    rows = [json.loads(line) for line in (dataset / "inputs.jsonl").read_text().splitlines()]
    expected = [turn["turn_id"] for dialogue in rows for turn in dialogue["turns"]]
    label_rows = [json.loads(line) for line in (dataset / "labels.jsonl").read_text().splitlines()]
    labels = {turn["turn_id"]: turn for dialogue in label_rows for turn in dialogue["turns"]}
    controls = ["CTRL-missing-baseline", "CTRL-ambiguous-issuer"]
    local_recipe = {
        "inputs.jsonl": "inputs_sha256",
        "labels.jsonl": "labels_sha256",
        "source_catalog.jsonl": "source_catalog_sha256",
    }
    rubric = json.loads(
        (ROOT / "specs/009-answer-evaluation/contracts/whole_answer_rubric.json").read_text()
    )
    rubric_sha = sha256(json.dumps(
        rubric, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode()).hexdigest()
    validated = {}
    for path in sorted((ROOT / "reports/public").glob("conversation49-*.json")):
        report = json.loads(path.read_text())
        assert report["rubric_sha256"] == rubric_sha
        for name, key in local_recipe.items():
            assert report["dataset"][key] == sha256((dataset / name).read_bytes()).hexdigest()
        if "quality" in report:
            assert "summary" not in report and report["schema_version"] == 1
            validated[path.name] = verify_candidate_conversation_report(report, expected, labels, controls)
            continue
        cases, summary = report["cases"], report["summary"]
        assert [case["id"] for case in cases] == expected + controls
        assert all(
            case["expected_outcome"] == labels[case["id"]]["expected_outcome"]
            and case["reference_ids"] == (
                labels[case["id"]]["source_ids"]
                if case["expected_outcome"] in ("answer", "partial_answer") else []
            )
            for case in cases[:len(expected)]
        )
        main = cases[:len(expected)]
        answerable = [c for c in main if c["expected_outcome"] in ("answer", "partial_answer")]
        delivered = [c for c in answerable if c["observed_outcome"] in ("answered", "partial_answer")]
        assert len(main) == summary["main_planned"] == 49
        assert sum(c["observed_outcome"] != "not_attempted" for c in main) == summary["main_attempted"]
        assert sum(c["strict_pass"] is True for c in main) == summary["main_strict_pass"]
        assert len(answerable) == summary["answerable_planned"] == 43
        assert len(delivered) == summary["answerable_delivered"]
        for cohort, result, include_missing in (
            (answerable, summary["all_answerable_scores_0_to_100"], True),
            (delivered, summary["delivered_answerable_scores_0_to_100"], False),
        ):
            for dimension, score in result.items():
                values = [(c["scores_1_to_5"] or {}).get(dimension) for c in cohort]
                if include_missing:
                    values = [v or 0 for v in values]
                else:
                    values = [v for v in values if v is not None]
                if values:
                    close(20 * mean(values), score)
                else:
                    assert score is None
        numeric = Counter(item["verdict"] for case in main for item in case["numeric_checks"] or [])
        assert numeric == summary["numeric_dispositions"]
        assert sum(len(labels[c["id"]]["numeric_checks"]) for c in main) == summary["numeric_checks_required"] == 16
        total = Decimal(summary["cost_usd"])
        assert total == sum(Decimal(c["ledger_cost_usd"] or "0") for c in cases)
        batches = report["environment"]["batches"]
        assert sum(Decimal(batch["ledger_cost_usd"]) for batch in batches) == total
        assert sum(batch["attempted"] for batch in batches) == sum(
            c["observed_outcome"] != "not_attempted" for c in cases
        )
        if report["environment"].get("planner_version"):
            assert all(
                Decimal(batch["ledger_cost_usd"]) + Decimal(batch["unresolved_usd"])
                <= Decimal(batch["cap_usd"]) < Decimal("0.20")
                for batch in batches
            )
        validated[path.name] = len(cases)
    return validated


def verify_supervisor_report():
    path = ROOT / "reports/public/financial-model-supervisor.json"
    if not path.is_file():
        return 0
    report = json.loads(path.read_text())
    assert report["schema_version"] == 1
    axes = ("completeness", "truthfulness", "faithfulness", "relevance", "clarity")
    cohort = ROOT / "data/evaluation/conversation_financial_draft"
    dialogue_rows = [json.loads(line) for line in (cohort / "inputs.jsonl").read_text().splitlines()]
    expected = {t["turn_id"] for row in dialogue_rows for t in row["turns"]}
    expected.update(("CTRL-missing-baseline", "CTRL-ambiguous-issuer"))
    independent = json.loads((ROOT / "data/evaluation/financial_routing/expectations.json").read_text())
    probe_ids = {p["id"] for p in independent["probes"]}
    expected.update(probe_ids)
    rubric = ROOT / "specs/009-answer-evaluation/contracts/whole_answer_rubric.json"
    config = ROOT / "configs/conversation-memory-evaluation.json"
    runs = report["runs"]
    assert {"initial", "targeted"} <= runs.keys() <= {"initial", "targeted", "release", "holdout"}
    if {"release", "holdout"} <= runs.keys():
        assert all(
            runs["release"][key] == runs["holdout"][key]
            for key in ("runtime_sha256", "config_sha256", "rubric_sha256", "publication_sha256", "facts")
        )
    for name, expected_count in (("release", len(expected)), ("holdout", 6)):
        rerun = report["acceptance"][name]
        status = rerun["run_status"]
        assert rerun["planned_per_arm"] == expected_count
        assert rerun["attempted"].keys() == {"B", "C"}
        assert all(0 <= count <= expected_count for count in rerun["attempted"].values())
        assert status in {"completed", "stopped", "pending"}
        assert (status == "completed") == (name in runs)
        if status == "completed":
            assert all(count == expected_count for count in rerun["attempted"].values())
    verified = 0
    for name, run in runs.items():
        assert run["rubric_sha256"] == sha256(rubric.read_bytes()).hexdigest()
        assert run["config_sha256"] == sha256(config.read_bytes()).hexdigest()
        if name in {"release", "holdout"}:
            assert re.fullmatch(r"[a-f0-9]{64}", run["runtime_sha256"])
        if name == "holdout":
            assert re.fullmatch(r"[a-f0-9]{64}", run["holdout_sha256"])
        cases = run["cases"]
        case_ids = {case["id"] for case in cases}
        assert len(case_ids) == len(cases)
        if name in {"initial", "release"}:
            assert case_ids == expected
            assert {case["id"] for case in cases if case["cohort"] == "independent"} == probe_ids
        elif name == "targeted":
            assert len(case_ids) == 30 and case_ids <= expected
            assert {case["id"] for case in cases if case["cohort"] == "independent"} == case_ids & probe_ids
        else:
            assert len(case_ids) == 6 and not case_ids & expected
            assert all(case["cohort"] == "independent" for case in cases)
        assert all(case["arms"].keys() == {"B", "C"} for case in cases)
        assert all(case["answerable"] == (case["expected_outcome"] in {"answer", "partial_answer"}) for case in cases)
        assert all(
            re.fullmatch(r"[a-f0-9]{64}", arm["packet_sha256"])
            for case in cases for arm in case["arms"].values()
        )
        assert all(
            arm["outcome"] != "not_attempted" and type(arm["strict"]) is bool
            for case in cases for arm in case["arms"].values()
        )
        assert run["cohorts"].keys() == (
            {"all", "independent"} if name == "holdout" else {"all", "independent", "development"}
        )
        stage_keys = {"candidate", "coarse_top80", "shortlist", "context"}
        assert all(
            stage in stage_keys and 0 <= coverage <= 1
            for case in cases for arm in case["arms"].values()
            for stage, coverage in arm["source_span_coverage"].items()
        )
        paired = [
            case for case in cases
            if all("context" in arm["source_span_coverage"] for arm in case["arms"].values())
        ]
        assert run["paired_context_coverage"]["n"] == len(paired)
        for arm in ("B", "C"):
            context_values = [case["arms"][arm]["source_span_coverage"]["context"] for case in paired]
            assert run["paired_context_coverage"]["macro"][arm] == (
                round(mean(context_values), 4) if context_values else None
            )
            for key, summary in run["cohorts"].items():
                selected = [c for c in cases if key == "all" or c["cohort"] == key]
                arms = [c["arms"][arm] for c in selected]
                row = summary[arm]
                assert row["planned"] == len(arms)
                assert row["attempted"] == sum(a["outcome"] != "not_attempted" for a in arms)
                assert row["strict_pass"] == sum(a["strict"] for a in arms)
                scores = [c["arms"][arm]["scores"] for c in selected if c["answerable"]]
                assert len(scores) == row["answerable"]
                assert all(len(s) == len(axes) and all(type(value) is int and 0 <= value <= 5 for value in s) for s in scores)
                for i, axis in enumerate(axes):
                    assert row["rubric"][axis] == (round(20 * mean(s[i] for s in scores), 2) if scores else None)
                numbers = Counter(n for a in arms for n in a["numbers"])
                assert row["numeric"] == {"expected": sum(numbers.values()), **numbers}
                assert row["usage"]["provider_calls"] == sum(a["provider_calls"] for a in arms)
                assert Decimal(row["usage"]["cost_usd"]) == sum(Decimal(a["cost_usd"]) for a in arms)
                for stage in stage_keys:
                    values = [a["source_span_coverage"][stage] for a in arms if stage in a["source_span_coverage"]]
                    assert row["rag"][stage] == {
                        "n": len(values), "macro_coverage": round(mean(values), 4) if values else None,
                    }
            verified += len(cases)
    budget = report["budget"]
    spent = sum(Decimal(run["settled_usd"]) for run in budget["phases"])
    held = sum(Decimal(run["unresolved_usd"]) for run in budget["phases"])
    assert spent == Decimal(budget["settled_usd"]) and held == Decimal(budget["unresolved_usd"])
    assert all(
        Decimal(phase["settled_usd"]) + Decimal(phase["unresolved_usd"]) <= Decimal(phase["cap_usd"])
        for phase in budget["phases"]
    )
    assert spent + held <= Decimal(budget["cap_usd"]) == Decimal("3.00")
    return verified


def main():
    checked = 0
    for name in ("context", "rerank"):
        d = load(name)
        for summary in d["metrics"]:
            rows = [r for r in d["per_question"] if r["variant"] == summary["variant"]]
            assert len(rows) == summary["n"] == 20
            close(mean(r["score"]["recall"] for r in rows), summary["macro_recall"])
            assert sum(r["score"]["groups_found"] for r in rows) == summary["micro_found"]
            assert sum(r["score"]["groups_required"] for r in rows) == 225
            assert sum(r["score"]["complete"] for r in rows) == summary.get(
                "complete", summary.get("complete_questions")
            )
            checked += 1
    for name in ("focused", "coarse"):
        d = load(name)
        group = "arm" if name == "focused" else "variant"
        for summary in d["summary"]:
            rows = [r for r in d["per_question"] if r[group] == summary[group]]
            assert len(rows) == summary["n"] == 20
            for stage in (
                ("candidate", "shortlist", "context")
                if name == "focused"
                else ("shortlist", "context")
            ):
                close(mean(r[stage]["recall"] for r in rows), summary[stage]["macro_recall"])
                assert sum(r[stage]["groups_found"] for r in rows) == summary[stage]["micro_found"]
                assert sum(r[stage]["groups_required"] for r in rows) == 225
            checked += 1
    d = load("serving")
    for summary in d["metrics"]:
        rows = [
            r
            for r in d["per_question"]
            if (r["arm"], r["ranker"]) == (summary["arm"], summary["ranker"])
        ]
        assert len(rows) == summary["n"] == 20
        assert sum(r["sql_jobs"] for r in rows) == summary["sql_jobs"] == 342
        for stage in ("candidate", "ranked_candidate", "final_context"):
            close(mean(r["scores"][stage]["recall"] for r in rows), summary[stage])
        assert (
            sum(r["scores"]["final_context"]["groups_found"] for r in rows)
            == summary["groups_found"]
        )
        assert sum(r["scores"]["final_context"]["complete"] for r in rows) == summary["complete"]
        checked += 1
    demo = load("recorded_demo")["success"]
    cited = set(re.findall(r"\[(E\d+)\]", json.dumps(demo["structured_answer"])))
    assert cited <= {e["citation"] for e in demo["evidence"]}
    paths = [
        ROOT / "README.md",
        ROOT / "README.zh-CN.md",
        *sorted((ROOT / "docs").glob("*.md")),
        *sorted((ROOT / "reports/public").rglob("*.md")),
    ]
    links = 0
    for path in paths:
        text = re.sub(r"```.*?```", "", path.read_text(), flags=re.DOTALL)
        for target in re.findall(r"!?\[[^\]]*\]\(([^)]+)\)", text):
            target = target.strip().strip("<>")
            if urlsplit(target).scheme or target.startswith("#"):
                continue
            local = (path.parent / unquote(target.split("#", 1)[0])).resolve()
            assert local.is_relative_to(ROOT) and local.exists(), (
                f"{path.name}: broken local link {target}"
            )
            links += 1
    print(
        json.dumps(
            {
                "experiment_arms_recomputed": checked,
                "local_doc_links": links,
                "demo_citations_resolve": True,
                "baseline_cases_recomputed": verify_baseline41(),
                "conversation_cases_recomputed": verify_conversation_reports(),
                "supervisor_attempts_recomputed": verify_supervisor_report(),
            }
        )
    )


if __name__ == "__main__":
    main()
