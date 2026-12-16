"""Offline dataset inventory and separation checks. No runtime or network invocation."""

import json
import re
import unicodedata
from collections import Counter

from finrag.core.config import ROOT
from finrag.core.files import digest, read_jsonl
from finrag.evaluation.conversation_live import runtime_schedule
from finrag.evaluation.supervisor_cases import audit

BASE = ROOT / "data/evaluation"
DEVELOPMENT = BASE / "scenario_development"
SEALED = BASE / "supervisor_balance/validation"
REGRESSION = BASE / "supervisor_balance/qualification"
POLICY = BASE / "evaluation_policy.json"


def fingerprint(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    clean = re.sub(r"[\W_]+", "", text)
    if not clean:
        raise ValueError("empty_message")
    # Normalize numerical substitutions separately so a different year does not hide a template.
    template = re.sub(r"\d+", "#", clean)
    grams = {template[i:i + 3] for i in range(len(template) - 2)}
    return digest(clean), grams


def collisions(left, right):
    """Return counts only, never an example, ID, or similarity to a particular sealed item."""
    a, b = ([fingerprint(q) for q in items] for items in (left, right))
    hashes = {h for h, _ in b}
    exact = near = 0
    for h, x in a:
        if h in hashes:
            exact += 1
        elif len(x) >= 8 and any(
            len(y) >= 8 and 2 * len(x & y) >= 0.8 * (len(x) + len(y)) for _, y in b
        ):
            near += 1
    return {"exact": exact, "near": near}


def dialogue_rows(folder):
    groups = read_jsonl(folder / "inputs.jsonl")
    labels = read_jsonl(folder / "labels.jsonl")
    turns = [t for g in groups for t in g["turns"]]
    return {
        "questions": [t["message"] for t in turns],
        "dialogue_ids": {g["dialogue_id"] for g in groups},
        "turn_ids": {t["turn_id"] for t in turns},
        "families": {fingerprint(g["family"])[0] for g in labels},
    }


def overlap(left, right):
    return {
        **collisions(left["questions"], right["questions"]),
        **{name: len(left[name] & right[name]) for name in ("dialogue_ids", "turn_ids", "families")},
    }


def inspect_seal(folder, exposed):
    if not folder.exists():
        return {"status": "unavailable"}
    try:
        manifest = json.loads((folder / "manifest.json").read_bytes())
        for name in ("inputs.jsonl", "labels.jsonl", "source_catalog.jsonl"):
            if digest((folder / name).read_bytes()) != manifest["file_sha256"][name]:
                raise ValueError
        hidden = dialogue_rows(folder)
        found = overlap(hidden, exposed)
    except (KeyError, TypeError, ValueError, OSError, AttributeError):
        raise ValueError("sealed_integrity_check_failed") from None
    return {"status": "quarantine" if any(found.values()) else "automatic_checks_only", **found}


def inventory():
    """Keep aliases and descendants visible. Never sum these counts as independent samples."""
    prior = {"questions": [], "dialogue_ids": set(), "turn_ids": set(), "families": set()}
    entries = []

    def record(name, role, questions, dialogues=None):
        entries.append({"dataset": name, "role": role, "rows": len(questions), "dialogues": dialogues,
                        "previous_matches": collisions(questions, prior["questions"])})
        prior["questions"].extend(questions)

    def include(folder, role):
        sample = dialogue_rows(folder)
        record(str(folder.relative_to(BASE)), role, sample["questions"], len(sample["dialogue_ids"]))
        for field in ("dialogue_ids", "turn_ids", "families"):
            prior[field].update(sample[field])

    for name in ("golden_v1.jsonl", "user_seeds_v2.jsonl", "golden_v2/retrieval_queries.jsonl",
                 "golden_v3/retrieval_queries.jsonl", "baseline41/retrieval_queries.jsonl",
                 "pilot/retrieval_queries.jsonl", "pilot_review/queries.jsonl", "ragas_reference.jsonl"):
        record(name, "reference_or_derived", [r.get("question") or r["user_input"] for r in read_jsonl(BASE / name)])
    for name in ("conversation_financial_draft", "conversation_memory_long_draft",
                 "conversation_memory_acceptance_draft"):
        include(BASE / name, "known_regression")
    _, schedule = runtime_schedule()
    extra = [g for g in schedule if g.get("setup_user")]
    probes = json.loads((BASE / "financial_routing/expectations.json").read_bytes())["probes"]
    record("controls", "known_regression", [t["message"] for g in extra for t in g["turns"]], len(extra))
    prior["questions"].extend(g["setup_user"] for g in extra)
    record("financial_routing", "known_regression", [t["message"] for t in probes])
    for name in ("", "acceptance_extension", "confirmation", "crosscheck", "transfer", "replication",
                 "generalization", "qualification", "data_worker_development"):
        include(BASE / "supervisor_balance" / name, "known_regression")
    registered = {e["dataset"] for e in entries}
    for folder in BASE.glob("*/inputs.jsonl"):
        if folder.parent != DEVELOPMENT and folder.parent.name not in registered:
            raise ValueError("unclassified_input_family")
    for folder in (BASE / "supervisor_balance").glob("*/inputs.jsonl"):
        if folder.parent != SEALED and str(folder.parent.relative_to(BASE)) not in registered:
            raise ValueError("unclassified_supervisor_family")
    sample = dialogue_rows(DEVELOPMENT)
    check = overlap(sample, prior)
    internal = sample["questions"]
    repeated = sum(sum(collisions([q], internal[:idx]).values()) for idx, q in enumerate(internal))
    if repeated or len(sample["families"]) != len(sample["dialogue_ids"]):
        raise ValueError("development_internal_overlap")
    if any(check[k] for k in ("exact", "dialogue_ids", "turn_ids", "families")):
        raise ValueError("development_overlap")
    include(DEVELOPMENT, "development_review")
    return {"inventory": entries, "development_overlap": check, "sealed": inspect_seal(SEALED, prior)}


def check_scenarios(folder=DEVELOPMENT):
    # Existing source-cell validation reopens the local SEC filings and compares Decimal operands.
    result = audit(folder)
    groups = read_jsonl(folder / "labels.jsonl")
    _, runtime = runtime_schedule(folder)
    if [g["dialogue_id"] for g in groups] != [g["dialogue_id"] for g in runtime]:
        raise ValueError("dialogue_order_changed")
    counts, tags, schedules = Counter(), Counter(), Counter()
    for group in groups:
        if group["split"] != "development":
            raise ValueError("development_only")
        for i, row in enumerate(group["turns"], 1):
            if row["turn_id"] != f"{group['dialogue_id']}.T{i:02d}" or not all(
                row[key] for key in ("acceptable_behavior", "material_error", "tags")
            ):
                raise ValueError("incomplete_scenario")
            tags.update(row["tags"])
            if row["expected_outcome"] in {"answer", "partial_answer"}:
                route = row["expected_route"]
                counts[route] += 1
                if route == "mixed":
                    schedules[row["expected_schedule"]] += 1
                if route != "research" and not row["numeric_checks"]:
                    raise ValueError("missing_numeric_checks")
    design = json.loads((folder / "manifest.json").read_bytes())["design"]
    if counts != Counter(dict.fromkeys(("data", "research", "mixed"), design["answerable_per_route"])):
        raise ValueError("unbalanced_scenario_coverage")
    if schedules != Counter(dict.fromkeys(("dependent", "independent"), design["mixed_per_schedule"])):
        raise ValueError("unbalanced_schedule_coverage")
    if any(result["outcomes"].get(k) != design["controls_per_type"] for k in ("clarify", "insufficient_evidence")):
        raise ValueError("missing_boundary_controls")
    if sum(bool(t["depends_on_turn_ids"]) for g in groups for t in g["turns"]) != design["followups"]:
        raise ValueError("unexpected_history_coverage")
    return dict(result, schedules=dict(schedules), tags=dict(tags))


def review_sheet(folder=DEVELOPMENT):
    _, groups = runtime_schedule(folder)
    labels = read_jsonl(folder / "labels.jsonl")
    sources = {r["id"]: r for r in read_jsonl(folder / "source_catalog.jsonl")}
    meta = json.loads((folder / "manifest.json").read_bytes())
    lines = [
        f"# 均衡开发集 · {meta['version']}", "",
        "仅用于开发回归。已完成助手复核与原始财报核对，未经独立人工验收。以下是参考标准，没有模型实测成绩。",
        "", "核对金额时区分报告版本、事实财年、单位及方向。答案中的等值表达可接受，用户明确要求的展示精度单独评判。",
        ("超出要求的背景通常影响相关性。只有误导性的事实、计算或归因错误才标为重大错误。"
        "证据不足时须说明不能推出什么，允许等义表述和支持相同口径的其他原文。"),
    ]
    for group, label in zip(groups, labels, strict=True):
        lines.extend(["", f"## {label['dialogue_id']} {label['title']} · 截至 {group['as_of']}"])
        for t, r in zip(group["turns"], label["turns"], strict=True):
            lines.extend(["", "### " + t["turn_id"] + "　" + t["message"], "",
                          " · ".join(str(x) for x in [r["expected_route"], r["expected_outcome"],
                            r["expected_schedule"], *r["depends_on_turn_ids"]] if x),
                          "", r["acceptable_behavior"]])
            for n in r["numeric_checks"]:
                cells = "，".join(f"{v['source_id']} {v['period']} {v['row']} {v['value']}" for v in n["inputs"])
                lines.append(f"- {n['metric']}　{n['expected']} {n['unit']} ± {n['absolute_tolerance']} "
                             f"（{n['operation']}，{cells}）")
            if note := r.get("review_note"):
                lines.extend(["", "**判分说明**　" + note])
            lines.extend(["", "**错误示例**　" + r["material_error"], "",
                          " · ".join(f"[{sources[k]['document_id']} · {k.split('.')[-1]}]({sources[k]['source_url']})" for k in r["source_ids"])])
    return "\n".join(lines).rstrip() + "\n"
