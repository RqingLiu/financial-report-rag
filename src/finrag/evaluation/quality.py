"""Offline cohort audit and post-run scorecard. Never execute an agent or a provider."""
import argparse
import csv
import json
from collections import Counter
from pathlib import Path
from statistics import mean

from finrag.core.config import ROOT
from finrag.core.files import atomic_json, digest, read_jsonl, write_jsonl
from finrag.evaluation.benchmark import stage_metrics
from finrag.evaluation.cohorts import (
    DEVELOPMENT,
    POLICY,
    REGRESSION,
    check_scenarios,
    inventory,
    review_sheet,
)
from finrag.evaluation.conversation_live import runtime_schedule
from finrag.evaluation.conversation_stages import RUBRIC, retrieval_observations
from finrag.evaluation.rubric import DIMENSIONS
from finrag.evaluation.supervisor_review import metering, packets, reference_failure, reviewed

OUTPUT = ROOT / "reports/current/evaluation-audit"
ROUTES = ("data", "research", "mixed")
BOUNDARIES = {"clarify", "insufficient_evidence"}


def verify_freeze(folder, policy_file, rubric):
    """Check the development snapshot before exporting review packets or accepting grades."""
    lock = json.loads((folder / "freeze.json").read_bytes())
    manifest = json.loads((folder / "manifest.json").read_bytes())
    if (
        lock["purpose"] != "development_only"
        or lock["version"] != manifest["version"]
        or manifest["review_status"] != "frozen_development_assistant_reviewed"
        or lock["manifest_sha256"] != digest((folder / "manifest.json").read_bytes())
        or lock["policy_sha256"] != digest(policy_file.read_bytes())
        or lock["rubric_sha256"] != digest(rubric.read_bytes())
        or lock["review_sha256"] != digest((folder / "review.zh-CN.md").read_bytes())
        or any(manifest["file_sha256"][f] != digest((folder / f).read_bytes())
               for f in ("inputs.jsonl", "labels.jsonl", "source_catalog.jsonl"))
    ):
        raise ValueError("frozen_development_artifact_changed")


def policy():
    verify_freeze(DEVELOPMENT, POLICY, RUBRIC)
    cfg = json.loads(POLICY.read_bytes())
    if (tuple(cfg["dimensions"]) != DIMENSIONS or tuple(cfg["routes"]) != ROUTES
            or cfg["scenario_manifest_sha256"] != digest((DEVELOPMENT / "manifest.json").read_bytes())
            or cfg["rubric_sha256"] != digest(RUBRIC.read_bytes())):
        raise ValueError("policy_contract_changed")
    return cfg


def ratio(n, d):
    return {"pass": n, "total": d, "rate": n / d if d else None}


def summarize(rows):
    """One row per scheduled turn, including explicit zeroes for non-delivery."""
    answerable = [r for r in rows if r["route"] != "control"]
    controls = [r for r in rows if r["route"] == "control"]
    if not rows or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("empty_or_duplicate_turns")
    if any(r["route"] not in ROUTES for r in answerable):
        raise ValueError("unknown_expected_route")

    def dimensions(group):
        if not group:
            return None
        return {k: mean(r["points"][j] if r["delivered"] else 0 for r in group)
                for j, k in enumerate(DIMENSIONS)}

    strata = {role: [r for r in answerable if r["route"] == role] for role in ROUTES}
    by_role = {role: dimensions(group) for role, group in strata.items()}
    macro = {k: mean(v[k] for v in by_role.values()) for k in DIMENSIONS} if all(by_role.values()) else None
    groups = {r["dialogue"] for r in rows}
    passed = sum(all(r["strict"] for r in rows if r["dialogue"] == d) for d in groups)
    return {
        "planned": len(rows), "by_turn": dimensions(answerable), "by_route": by_role,
        "route_macro": macro, "counts": {k: len(v) for k, v in strata.items()},
        "delivered_only": dimensions([r for r in answerable if r["delivered"]]),
        "non_delivery": ratio(sum(not r["delivered"] for r in answerable), len(answerable)),
        "delivery_by_route": {k: ratio(sum(r["delivered"] for r in v), len(v)) for k, v in strata.items()},
        "delivered_by_route": {k: dimensions([r for r in v if r["delivered"]]) for k, v in strata.items()},
        "delivery": ratio(sum(r["delivered"] for r in answerable), len(answerable)),
        "boundary": ratio(sum(r["strict"] for r in controls), len(controls)),
        "strict": ratio(sum(r["strict"] for r in rows), len(rows)),
        "dialogues": ratio(passed, len(groups)),
        "numeric": ratio(sum(r["correct"] for r in rows), sum(r["checks"] for r in rows)),
    }


def gates(summary, failures):
    cfg = policy()["development"]
    checks = {
        "sample": (min(summary["counts"].values()) >= cfg["min_answerable_per_route"]
                   and summary["boundary"]["total"] >= cfg["min_boundary"]),
        "dimensions": all(
            bool(summary[key]) and min(summary[key].values()) > cfg["dimension_exclusive_floor"]
            for key in ("by_turn", "route_macro")
        ),
        "weakest_route": all(
            bool(scores) and min(scores.values()) > cfg["min_each_route_dimension_exclusive"]
            for scores in summary["by_route"].values()
        ),
        "dialogues": summary["dialogues"]["rate"] >= cfg["minimum_dialogue_pass_rate"],
        "material": failures.get("material", 0) <= cfg["max_material_errors"],
        "cutoff": failures.get("cutoff", 0) <= cfg["max_cutoff_violations"],
        "references": sum(failures.get(k, 0) for k in ("missing_reference", "unbound_reference"))
                      <= cfg["max_reference_failures"],
    }
    for key in ("delivery", "numeric", "strict", "boundary"):
        rate = summary[key]["rate"]
        checks[key] = rate is not None and rate >= cfg[key + "_min"]
    return checks


def required_components(label):
    names = ["decision"]
    if label["depends_on_turn_ids"]:
        names.append("memory")
    if label["expected_outcome"] in BOUNDARIES:
        return names
    names.extend(("native_plan", "effective_plan", "generation", "support"))
    route = label["expected_route"]
    if route != "research":
        names.append("data")
    if route != "data":
        names.append("research")
    if route == "mixed":
        names.append("join")
    return names


def observations(packet, trace):
    """Track research spans separately from operands already owned by Data."""
    label = packet["reference_and_criteria"]
    if label["expected_route"] == "data" or label["expected_outcome"] in BOUNDARIES:
        return {}
    operands = {v["source_id"] for n in label["numeric_checks"] for v in n["inputs"]}
    groups = [[{**{k: ref[k] for k in ("document_id", "block_id", "start", "end")}, "quote": ref["text"]}]
              for ref in packet["reference_spans"] if ref["id"] not in operands]
    result = stage_metrics({"evidence_groups": groups}, retrieval_observations(trace))
    return {k: v.get("value") for k, v in result.items() if k != "coarse_retention"}


def template(packet):
    return {
        "turn_id": packet["turn_id"], "packet_sha256": packet["packet_sha256"],
        "policy_sha256": digest(POLICY.read_bytes()), "reason": "", "strict_pass": None,
        "material_error": None, "numeric_checks": [None] * len(packet["reference_and_criteria"]["numeric_checks"]),
        "dimensions": {k: {"score": None, "reason": "", "answer_quote": "", "source_excerpts": []}
                       for k in DIMENSIONS},
        "components": {k: {"pass": None, "reason": ""} for k in required_components(packet["reference_and_criteria"])},
    }


def evaluate(items, verdicts, receipts):
    # Reuse checks for hash-bound judgments, source excerpts, unsafe dates and citation ownership.
    reviewed_panel = reviewed(items, verdicts)
    minimum = policy()["development"]["strict_answer_dimension_min"]
    verdict_map = {v["turn_id"]: v for v in verdicts}
    traces = {r["id"]: r["trace"] for r in receipts}
    eligible, hits, missing = Counter(), Counter(), Counter()
    records, spans = [], []
    for p in items:
        key = p["turn_id"]
        v, label = verdict_map[key], p["reference_and_criteria"]
        if v["policy_sha256"] != digest(POLICY.read_bytes()):
            raise ValueError("stale_evaluation_policy")
        needed = required_components(label)
        if set(v["components"]) != set(needed):
            raise ValueError("component_denominator_changed")
        for name in needed:
            finding = v["components"][name]
            value = finding["pass"]
            if (value is not None and type(value) is not bool) or not finding["reason"].strip():
                raise ValueError("invalid_component_finding")
            if p["error"] == "missing_receipt" and value is not None:
                raise ValueError("unobserved_component_credit")
            eligible[name] += 1
            hits[name] += int(value is True)
            missing[name] += int(value is None)
        control = label["expected_outcome"] in BOUNDARIES
        delivered = bool(not p["error"] and p["actual_response"].strip()
                         and p["actual_outcome"] in {"answered", "partial_answer"})
        if not control and not delivered and v["components"]["generation"]["pass"]:
            raise ValueError("undelivered_generation_credit")
        if not control and delivered and v["strict_pass"] and any(
            v["dimensions"][n]["score"] < minimum for n in DIMENSIONS
        ):
            raise ValueError("strict_below_rubric_minimum")
        if v["strict_pass"] and any(v["components"][n]["pass"] is False for n in
                                    ("support", "decision", "generation") if n in needed):
            raise ValueError("strict_contradicts_delivery")
        refs = reference_failure(p, required=not control)
        records.append({
            "id": key, "dialogue": key.split(".")[0], "route": "control" if control else label["expected_route"],
            "delivered": delivered, "strict": v["strict_pass"] and not refs,
            "points": [20 * v["dimensions"][k]["score"] for k in DIMENSIONS] if delivered and not control
                      else [] if control else [0] * len(DIMENSIONS),
            "correct": v["numeric_checks"].count("correct"), "checks": len(v["numeric_checks"]),
        })
        if obs := observations(p, traces.get(key, {})):
            spans.append(obs)
    summary = summarize(records)
    failures = reviewed_panel["failures"]
    checks = gates(summary, failures)
    checks["component_coverage"] = not sum(missing.values())
    checks["scheduled_receipts"] = len(receipts) == len(items)
    recall = {}
    for key in spans[0] if spans else ():
        values = [s[key] for s in spans if s[key] is not None]
        recall[key] = {"measured": len(values), "eligible": len(spans), "mean": mean(values) if values else None}
    return {
        **summary, "failures": failures, "checks": checks, "development_thresholds_met": all(checks.values()),
        "components": {k: dict(ratio(hits[k], n), unknown=missing[k]) for k, n in eligible.items()},
        "research_block_recall": recall,
        "promotion": "not_assessed", "records": records,
    }


def historical(folder):
    """Re-aggregate recorded decisions without inferring new labels or awarding promotion."""


    old = folder / "regression63"
    dev = json.loads((old / "audit.json").read_bytes())
    labels = {r["turn_id"]: r for g in read_jsonl(REGRESSION / "labels.jsonl") for r in g["turns"]}
    _, inputs = runtime_schedule(REGRESSION)
    questions = {t["turn_id"]: t["message"] for g in inputs for t in g["turns"]}
    reports = {}
    for name, path, arms in (
        ("development63", old / "paired.csv", ("优化前", "优化后")),
        ("retired17", folder / "independent17/turns.csv", ("single", "released", "candidate")),
    ):
        legacy = name == "development63"
        with path.open(encoding="utf-8-sig", newline="") as stream:
            saved = list(csv.DictReader(stream))
        results = {}
        for arm in arms:
            rows = []
            for r in saved:
                if r.get("run", r.get("arm")) != arm:
                    continue
                key = r["id"]
                label = dev[key] if legacy else labels[key]
                question = label["question"] if legacy else questions[key]
                control = not label["answerable"] if legacy else label["expected_outcome"] in BOUNDARIES
                route = label["expected_route"]
                if route == "data_then_research":
                    route = "mixed"
                digits = r["score"]
                ok = r.get("actual", r.get("outcome")) in {"answered", "partial_answer"} and bool(r["answer"].strip())
                if legacy:
                    nums = list(r["number"].replace("-", ""))
                    count = label["number_count"]
                else:
                    nums = [] if r["numeric"] == "—" else r["numeric"].split("/")
                    count = len(label["numeric_checks"])
                if (question != r["question"] or count != len(nums) or r["strict"] not in {"True", "False"}
                        or (not control and (len(digits) != 5 or set(digits) - set("012345")))):
                    raise ValueError("historical_label_mismatch:" + key)
                rows.append({"id": key, "dialogue": key.split(".")[0], "route": "control" if control else route,
                                 "delivered": ok, "strict": r["strict"] == "True", "checks": count,
                                 "correct": nums.count("c" if legacy else "correct") if ok else 0,
                                 "points": [] if control else [int(x)*20 for x in digits]})
            if {r["id"] for r in rows} != (dev if legacy else labels).keys() or len(rows) != (63 if legacy else 17):
                raise ValueError("missing_scheduled_turns")
            results[arm] = summarize(rows)
            if arm == arms[-1]:
                for r in rows:
                    key = r["id"]
                    archive = old if legacy else folder / "independent17/results/candidate" / r["dialogue"]
                    record = json.loads((archive / "receipts" / f"{key}.json").read_bytes())
                    if record["id"] != key:
                        raise ValueError("historical_receipt_mismatch")
                    trace = record["trace"]
                    writer = trace["usage"]["provider_attempts_by_purpose"].get("deepseek:planned_answer", 0)
                    if bool(writer) != bool((trace.get("generation") or {}).get("messages")):
                        raise ValueError("historical_writer_mismatch")
                    r["path"] = "missing" if not r["delivered"] else "writer" if writer else "other"
                paths = {}
                for group in ("writer", "other", "missing"):
                    part = [r for r in rows if r["path"] == group and r["route"] != "control"]
                    paths[group] = {"count": len(part), "dimensions": summarize(part)["by_turn"] if part else None}
                results[arm]["delivery_paths"] = paths
        reports[name] = {"source_sha256": digest(path.read_bytes()), "arms": results}
    return reports


def audit_report(audit):
    lines = [
        "# 数据集审计", "",
        "每行是该数据源的原始规模。匹配数按表中顺序对之前所有来源查重，不是跨集唯一意图计数。",
        "已知的复用数据和对照问题不会作为独立验收样本。", "",
        "|数据来源|用途|对话|题目|与前序相同|近似模板|", "|---|---|---:|---:|---:|---:|",
    ]
    for r in audit["inventory"]:
        prev = r["previous_matches"]
        lines.append(f"|{r['dataset']}|{r['role']}|{r['dialogues'] or '—'}|{r['rows']}|{prev['exact']}|{prev['near']}|")
    lines.extend(["", "## 隔离检查", "",
                  "自动筛查不证明语义独立性。密封集不显示问题、答案、样本 ID 或相似片段。",
                  "", "开发集与既有数据的重叠计数 " + str(audit["development_overlap"]),
                  "", "密封集隔离检查 " + str(audit["sealed"])])
    d = audit["development"]
    lines.extend(["", "## 新增开发样本", "",
                  (f"{d['dialogues']} 段对话、{d['turns']} 轮、{d['sources']} 个来源块、"
                  f"{d['numeric_checks']} 项可复算结果。开发集已冻结，尚无新增模型成绩。"),
                  "", "[逐轮评审](review.zh-CN.md) · [审计 JSON](audit.json)", "",
                  "|场景标签（可重叠）|回合|", "|---|---:|"])
    lines.extend(f"|{name}|{n}|" for name, n in sorted(d["tags"].items()))
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("audit")
    sub.add_parser("history")
    for mode in ("prepare", "score"):
        cmd = sub.add_parser(mode)
        cmd.add_argument("--receipts", type=Path, required=True, help="Local chronological receipt JSONL")
        if mode == "score":
            cmd.add_argument("--ledger", type=Path, help="Optional local ledger to reconcile all charges")
            cmd.add_argument("--verdicts", type=Path, required=True)
        cmd.add_argument("--out", type=Path, required=True, help="New local directory under reports/current")
    args = parser.parse_args(argv)
    policy()
    meta = {"freeze_sha256": digest((DEVELOPMENT / "freeze.json").read_bytes()),
            "policy_sha256": digest(POLICY.read_bytes()), "rubric_sha256": digest(RUBRIC.read_bytes()),
            "dataset_sha256": digest((DEVELOPMENT / "manifest.json").read_bytes())}
    if args.action == "history":
        path = OUTPUT / "historical.json"
        atomic_json(path, {**meta, "historical_recalculation_only": historical(OUTPUT.parent / "offline-qualification/guard")})
    elif args.action == "audit":
        path = OUTPUT / "audit.json"
        panel, audit = check_scenarios(), inventory()
        audit["development"] = panel
        atomic_json(path, {**meta, **audit})
        atomic_json(OUTPUT / "audit.md", audit_report(audit), raw=True)
        atomic_json(OUTPUT / "review.zh-CN.md", review_sheet(), raw=True)
        if audit["sealed"]["status"] == "quarantine" or audit["development_overlap"]["near"]:
            raise ValueError("quarantine_pending_review")
    else:
        check_scenarios()
        if not args.out.resolve().is_relative_to((ROOT / "reports/current").resolve()) or args.out.exists():
            raise ValueError("use_new_private_output_directory")
        meta["receipts_sha256"] = digest(args.receipts.read_bytes())
        data = read_jsonl(args.receipts)
        items = packets(DEVELOPMENT, data)
        if args.action == "prepare":
            path = args.out / "packets.jsonl"
            write_jsonl(path, items)
            write_jsonl(args.out / "review-template.jsonl", [template(p) for p in items])
            atomic_json(args.out / "meta.json", meta)
        else:
            path = args.out / "score.json"
            result = evaluate(items, read_jsonl(args.verdicts), data)
            resources = metering(data, read_jsonl(args.ledger)) if args.ledger else None
            atomic_json(path, {**meta, "verdicts_sha256": digest(args.verdicts.read_bytes()), **result,
                               "resources": resources, "resource_coverage": ratio(len(data), len(items))})
    print(path)
