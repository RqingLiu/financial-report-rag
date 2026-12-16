"""Audit supplemental Supervisor evaluation references outside the runtime input path."""

import argparse
import json
import re
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

from finrag.agent.conversation_cutoff import resolve_cutoff
from finrag.core.config import ROOT
from finrag.core.files import digest, read_jsonl
from finrag.evaluation.conversation_live import runtime_schedule
from finrag.evaluation.conversation_replay import LocalSourceReceipts, unique_rows
from finrag.evaluation.conversation_stages import RUBRIC

DATASET = ROOT / "data/evaluation/supervisor_balance"
VALUE = re.compile(r"(?<![\d.])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?![\d.])")


def reference_result(operation, operands):
    match operation, operands:
        case "lookup", (value,):
            return value
        case "mean", values if len(values) >= 2:
            return sum(values) / len(values)
        case "to_billions", (value,):
            return value / 1000
        case "subtract", (left, right):
            return left - right
        case "subtract_to_billions", (left, right):
            return (left - right) / 1000
        case "subtract_proxy_change", (now, capex, before, prior_capex):
            return (now - capex) - (before - prior_capex)
        case "rate_pct", (amount, base):
            return amount / base * 100
        case "yoy_pct", (current, prior) if prior > 0:
            return (current - prior) / prior * 100
        case "rate_difference", (left, left_base, right, right_base):
            return (left / left_base - right / right_base) * 100
        case _:
            raise ValueError(f"invalid_reference_operation:{operation}")


def normalized_message(message):
    return re.sub(r"[\W_]+", "", message.casefold())


def verify_frozen_inputs(manifest, cases):
    """Check the separate development schedule, including its probes and clarification controls."""
    _, original = runtime_schedule()
    frozen = [t for d in original for t in d["turns"]]
    probes = json.loads((DATASET.parent / "financial_routing/expectations.json").read_bytes())["probes"]
    messages = {normalized_message(t["message"]) for t in [*frozen, *probes]}
    if len(frozen) + len(probes) != 63 or digest(json.dumps(sorted(messages), ensure_ascii=False)) != manifest["frozen_input_sha256"]:
        raise ValueError("frozen_schedule_changed")
    if any(normalized_message(t["message"]) in messages for d in cases.values() for t in d["turns"]):
        raise ValueError("extension_reuses_frozen_prompt")


def bound_operand(operand, source):
    """Read a pinned amount from its actual statement row or a unique prose excerpt."""
    if "literal" in operand:
        literal = operand["literal"]
        if (
            not literal or source.count(literal) != 1 or len(matches := VALUE.findall(literal)) != 1
            or re.search(r"[-−(]\s*\$?\s*\d", literal)
        ):
            raise ValueError("ambiguous_literal")
        return Decimal(matches[0].replace(",", ""))

    def cells(line):
        return [s.strip() for s in line.split("|") if s.strip() not in {"", "$"}]

    rows = [cells(line) for line in source.splitlines() if "|" in line]
    selected = [i for i, row in enumerate(rows) if row and row[0] == operand["row"]]
    if len(selected) != 1:
        raise ValueError("ambiguous_financial_row")
    row = rows[selected[0]][1:]
    period = operand["period"]
    # Date rows can begin with a caption such as "For the year ended".
    headers = [
        [cell for cell in r if re.search(r"\b(?:19|20)\d{2}\b", cell)]
        for r in rows[:selected[0]] if period in r
    ]
    if (
        not row or len(headers) != 1 or len(headers[0]) != len(row)
        or len(set(headers[0])) != len(row) or period not in headers[0]
    ):
        raise ValueError("ambiguous_financial_period")
    amount = row[headers[0].index(period)]
    negative = amount.startswith("(") and amount.endswith(")")
    raw = amount[1:-1].strip() if negative else amount
    if not VALUE.fullmatch(raw):
        raise ValueError("invalid_financial_cell")
    value = Decimal(raw.replace(",", "")) * (-1 if negative else 1)
    if operand["sign"] == "reported":
        return value
    if operand["sign"] != "outflow_magnitude" or value > 0:
        raise ValueError("invalid_outflow_sign")
    return -value


def verify_extension(dataset, manifest, cases, labels):
    if not (base_hash := manifest.get("base_dataset_manifest_sha256")):
        return
    base = dataset.parent
    prior_suites = {base: base_hash}
    for key, expected in manifest.get("prior_suite_sha256", {}).items():
        if not re.fullmatch(r"[a-z][a-z_0-9]*", key) or (base / key).resolve().parent != base.resolve():
            raise ValueError("invalid_prior_suite_name")
        prior_suites[base / key] = expected

    used_families, used_turns, used_messages = set(), set(), set()
    for folder, expected in prior_suites.items():
        payload = (folder / "manifest.json").read_bytes()
        if digest(payload) != expected:
            raise ValueError("extension_base_manifest_mismatch")
        original = json.loads(payload)
        for name in ("inputs.jsonl", "labels.jsonl"):
            if digest((folder / name).read_bytes()) != original["file_sha256"][name]:
                raise ValueError(f"extension_base_artifact_mismatch:{name}")
        _, prior = runtime_schedule(folder)
        for group in prior:
            for turn in group["turns"]:
                used_turns.add(turn["turn_id"])
                used_messages.add(normalized_message(turn["message"]))
        used_families.update(group["family"] for group in read_jsonl(folder / "labels.jsonl"))

    for group in cases.values():
        for turn in group["turns"]:
            if turn["turn_id"] in used_turns:
                raise ValueError("extension_reuses_base_turn")
            message = normalized_message(turn["message"])
            if not message or message in used_messages:
                raise ValueError("extension_reuses_prompt")
            used_messages.add(message)
    if any(group["family"] in used_families or group["split"] != "acceptance" for group in labels.values()):
        raise ValueError("extension_reuses_base_family_or_development_split")


def audit(dataset=DATASET):
    manifest = json.loads((dataset / "manifest.json").read_text())
    if manifest["rubric_sha256"] != digest(RUBRIC.read_bytes()):
        raise ValueError("rubric_hash_mismatch")
    for name in ("labels.jsonl", "source_catalog.jsonl"):
        if manifest["file_sha256"][name] != digest((dataset / name).read_bytes()):
            raise ValueError(f"dataset_hash_mismatch:{name}")
    version, inputs = runtime_schedule(dataset)
    cases = unique_rows(inputs, "dialogue_id")
    labels = unique_rows(read_jsonl(dataset / "labels.jsonl"), "dialogue_id")
    if cases.keys() != labels.keys():
        raise ValueError("input_label_dialogue_mismatch")
    verify_extension(dataset, manifest, cases, labels)
    if "frozen_input_sha256" in manifest:
        verify_frozen_inputs(manifest, cases)
    binding = manifest.get("operand_binding")
    if binding not in {None, "source_cell_v1"} or bool(binding) != ("frozen_input_sha256" in manifest):
        raise ValueError("unknown_operand_binding")
    sources = read_jsonl(dataset / "source_catalog.jsonl")
    metadata = unique_rows(sources, "id")
    file_spans = LocalSourceReceipts(ROOT, sources)
    numeric_values, excerpts = {}, {}
    for key, ref in file_spans.refs.items():
        excerpt = file_spans.sources[key].text[ref.start:ref.end]
        excerpts[key] = excerpt
        numeric_values[key] = {Decimal(match.replace(",", "")) for match in VALUE.findall(excerpt)}
    seen_queries, used, splits, routes, outcomes = set(), set(), Counter(), Counter(), Counter()
    families, graded_routes = {}, {}
    for key, group in labels.items():
        split, family = group["split"], group["family"]
        if split not in {"development", "acceptance"} or families.setdefault(family, split) != split:
            raise ValueError(f"invalid_or_leaking_split:{key}")
        available = set()
        previous_cutoff = date.fromisoformat(cases[key]["as_of"])
        for item, row in zip(cases[key]["turns"], group["turns"], strict=True):
            tid = item["turn_id"]
            text = " ".join(item["message"].casefold().split())
            if tid != row["turn_id"] or not set(row["depends_on_turn_ids"]) <= available or text in seen_queries:
                raise ValueError(f"invalid_turn_alignment:{tid}")
            available.add(tid)
            seen_queries.add(text)
            cutoff = date.fromisoformat(row["expected_as_of"])
            observed = resolve_cutoff(item["message"], previous_cutoff)
            if observed.needs_clarification or observed.effective != cutoff:
                raise ValueError(f"unexplained_cutoff:{tid}")
            previous_cutoff = cutoff
            refs = set(row["source_ids"])
            route, outcome = row["expected_route"], row["expected_outcome"]
            if (not refs and outcome != "clarify") or any(
                date.fromisoformat(metadata[ref]["filed_at"]) > cutoff for ref in refs
            ):
                raise ValueError(f"unavailable_reference:{tid}")
            used.update(refs)
            if route not in {"data", "research", "mixed"} or outcome not in {"answer", "partial_answer", "insufficient_evidence", "clarify"}:
                raise ValueError(f"unexpected_label_category:{tid}")
            if row["expected_schedule"] not in {None, "independent", "dependent"} or (
                row["expected_schedule"] and route != "mixed"
            ):
                raise ValueError(f"unexpected_label_schedule:{tid}")
            splits[split] += 1
            routes[route] += 1
            outcomes[outcome] += 1
            if outcome in {"answer", "partial_answer"}:
                graded_routes.setdefault(split, Counter())[route] += 1
            for check in row["numeric_checks"]:
                operands = []
                for operand in check["inputs"]:
                    ref, value = operand["source_id"], Decimal(operand["value"])
                    if not value.is_finite() or ref not in refs or abs(value) not in numeric_values[ref]:
                        raise ValueError(f"unverified_operand:{tid}:{ref}")
                    if binding and bound_operand(operand, excerpts[ref]) != value:
                        raise ValueError(f"wrong_operand_cell:{tid}:{ref}")
                    operands.append(value)
                target, tolerance = Decimal(check["expected"]), Decimal(check["absolute_tolerance"])
                if not (target.is_finite() and tolerance.is_finite() and tolerance >= 0):
                    raise ValueError(f"invalid_numeric_reference:{tid}")
                if abs(reference_result(check["operation"], tuple(operands)) - target) > tolerance:
                    raise ValueError(f"invalid_reference_result:{tid}:{check['metric']}")
    if used != metadata.keys():
        raise ValueError("unused_reference_spans")
    return {
        "dataset": version,
        "review_status": manifest["review_status"],
        "dialogues": len(cases),
        "turns": sum(splits.values()),
        "split": dict(splits),
        "routes": dict(routes),
        "answerable_routes_by_split": graded_routes,
        "outcomes": dict(outcomes),
        "sources": len(used),
        "numeric_checks": sum(len(t["numeric_checks"]) for g in labels.values() for t in g["turns"]),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DATASET)
    print(json.dumps(audit(parser.parse_args().dataset), ensure_ascii=False))
