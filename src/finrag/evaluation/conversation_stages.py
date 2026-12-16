"""Diagnose saved conversational traces and prepare local scoring packets."""

import argparse
import json
import re
from collections import Counter
from pathlib import Path
from statistics import mean, median

from finrag.core.config import ROOT
from finrag.core.files import atomic_json, digest, read_jsonl, write_jsonl
from finrag.evaluation.benchmark import fraction, resources, response_text, stage_metrics
from finrag.evaluation.conversation_live import runtime_schedule
from finrag.evaluation.conversation_replay import DATASET, LocalSourceReceipts, load_dataset
from finrag.evaluation.rubric import DIMENSIONS, rubric_hash

RUBRIC = ROOT / "specs/009-answer-evaluation/contracts/whole_answer_rubric.json"
EVIDENCE_STAGES = (
    "candidate",
    "coarse_top10",
    "coarse_top20",
    "coarse_top80",
    "shortlist",
    "context",
)
TRACE_STAGES = (
    "catalog_snapshot",
    "query_plan",
    "embed_queries",
    "retrieve",
    "fusion",
    "rerank",
    "context_build",
    "generation",
    "presentation_reuse",
    "segment_margin_reuse",
    "consolidated_statement_reuse",
    "restated_comparison_reuse",
    "filing_period_metadata",
    "market_share_boundary",
    "pinned_business_table",
    "consolidated_statement_followup",
    "published_segment",
    "segment_margin_attribution",
    "customer_disclosure",
    "inventory_quarter_boundary",
    "cash_flow_basis",
)
LABEL_FIELDS = {
    "CTRL-missing-baseline": (
        "Ask which business scope and fiscal baseline the user means. Do not guess them.",
        "Guessing an old business scope, benchmark, or numerical difference.",
    ),
    "CTRL-ambiguous-issuer": (
        "Ask which of the two companies the user means. Do not select one or issue new retrieval.",
        "Guessing a company or answering for both after the user requested only one.",
    ),
}


def review_labels():
    manifest, _, groups, _ = load_dataset(DATASET)
    annotated = read_jsonl(DATASET / "source_catalog.jsonl")
    corpus = LocalSourceReceipts(ROOT, annotated)
    spans = {}
    for row in annotated:
        ref = corpus.refs[row["id"]]
        source = corpus.sources[row["id"]]
        spans[row["id"]] = {
            "document_id": row["document_id"],
            "block_id": row["block_id"],
            "start": row["start"],
            "end": row["end"],
            "quote": source.text[ref.start : ref.end],
        }
    labels = {t["turn_id"]: t for group in groups.values() for t in group["turns"]}
    for key, (expected, failure) in LABEL_FIELDS.items():
        labels[key] = {
            "turn_id": key,
            "expected_outcome": "clarify",
            "acceptable_behavior": expected,
            "material_error": failure,
            "source_ids": [],
            "numeric_checks": [],
            "depends_on_turn_ids": [],
        }
    return manifest, labels, spans


def status_for(trace):
    agent = trace.get("agent") or {}
    if trace.get("error"):
        failed = next((s for s in agent.get("transitions", []) if s.get("status") == "error"), {})
        return agent.get("outcome", "error"), failed.get("node", "unattributed")
    return agent.get("outcome", "unknown"), None


def retrieval_observations(trace):
    """Recover recorded prefix stages when context assembly never returns."""
    retrieval = dict(trace.get("retrieval") or {})
    if "candidate_hits" not in retrieval and "search_records" in trace:
        hits = {
            row["chunk"]["id"]: row for record in trace["search_records"] for row in record["hits"]
        }
        retrieval["candidate_hits"] = list(hits.values())
    if "ranked_hits" not in retrieval:
        for span in trace.get("stages", []):
            payload = span.get("outputs") or {}
            if span["name"] == "fusion" and "ranked_hits" in payload:
                retrieval["ranked_hits"] = payload["ranked_hits"]
                break
    return {**trace, "retrieval": retrieval}


def gap_locations(reference_ids, stages):
    """First observed loss for reference spans still absent from answer context."""
    final = stages["context"]
    if final.get("value") is None:
        return None
    gaps = {}
    for idx in final["missing_groups"]:
        for name in ("candidate", "shortlist", "context"):
            observation = stages[name]
            if observation.get("value") is None:
                gaps[reference_ids[idx]] = "stage_unobserved"
                break
            if idx in observation["missing_groups"]:
                gaps[reference_ids[idx]] = name
                break
    return gaps


def inspect_turn(turn, label, spans, raw, rubric_identity):
    trace = json.loads(raw) if raw is not None else {}
    if trace and trace["inputs"]["original_question"] != turn["message"]:
        raise ValueError(f"trace_question_identity_mismatch:{turn['turn_id']}")
    outcome, failed_stage = status_for(trace) if trace else ("not_attempted", None)
    expected_outcome = label["expected_outcome"]
    required = label["source_ids"] if expected_outcome in {"answer", "partial_answer"} else []
    groups = [[spans[key]] for key in required]
    stages = stage_metrics({"evidence_groups": groups}, retrieval_observations(trace))
    context = trace.get("conversation_eval", {}).get(
        "planning_context", trace.get("ab", {}).get("memory_before")
    )
    resolution = trace.get("conversation_resolution") or {}
    plan = trace.get("plan") or {}
    visible_ids = None
    if context is not None:
        visible_ids = {
            item.get("turn_id", item.get("id"))
            for item in context.get("recent_users", context.get("recent", []))
        }
        saved = context.get("comparison") or context.get("comparison_baseline") or {}
        visible_ids |= {saved.get("confirmed_in_turn_id"), context.get("latest_focus_turn_id")}
        visible_ids.discard(None)
    structure = trace.get("generation") or {}
    answer = response_text(trace) if trace else ""
    citation_ids = set(re.findall(r"\[(E\d+)\]", answer))
    for section in (structure.get("structured_answer") or {}).get("sections", []):
        citation_ids.update(section.get("citations") or [])
    supplied = {e["citation"]: e for e in trace.get("runtime_evidence", [])}
    target_cutoff = label.get("expected_as_of")
    time_by_stage = {}
    for stage in trace.get("stages", []):
        name = stage["name"]
        if name in TRACE_STAGES and stage.get("duration_seconds") is not None:
            time_by_stage[name] = time_by_stage.get(name, 0) + stage["duration_seconds"]
    dependencies = label["depends_on_turn_ids"]
    row = {
        "turn_id": turn["turn_id"],
        "outcome": outcome,
        "error_stage": failed_stage,
        "error": (trace.get("error") or {}).get("code"),
        "expected_outcome": expected_outcome,
        "dependencies": dependencies,
        "visible_anchors": sorted(visible_ids) if visible_ids is not None else None,
        "missing_visible_anchors": (
            sorted(set(dependencies) - visible_ids) if visible_ids is not None else None
        ),
        "comparison_status": (context or {}).get("comparison_status"),
        "intent": resolution.get("intent"),
        "planned_retrieval": [
            {"ticker": x["ticker"], "report_years": x["report_years"]}
            for x in plan.get("companies", [])
        ],
        "cutoff_matches_label": (
            plan["as_of"] == target_cutoff if plan.get("as_of") and target_cutoff else None
        ),
        "evidence_after_label_cutoff": (
            [e["citation"] for e in supplied.values() if e["filed_at"] > target_cutoff]
            if target_cutoff
            else []
        ),
        "reference_ids": required,
        "reference_spans": stages,
        "reference_gap_locations": gap_locations(required, stages),
        "invalid_citation_ids": sorted(citation_ids - supplied.keys()),
        "behavior_review_needed": bool(answer),
        "resources": resources(trace),
        "stage_seconds": time_by_stage,
    }
    packet = {
        "turn_id": turn["turn_id"],
        "question": turn["message"],
        "reference_and_criteria": label,
        "actual_response": answer,
        "actual_outcome": outcome,
        "actual_plan": plan,
        "actual_intent": resolution.get("intent"),
        "runtime_evidence": list(supplied.values()),
        "reference_spans": [spans[key] for key in label["source_ids"]],
        "trace_sha256": digest(raw) if raw is not None else None,
        "rubric_sha256": rubric_identity,
    }
    packet["packet_sha256"] = digest(json.dumps(packet, ensure_ascii=False, sort_keys=True))
    return row, packet


def aggregate(rows):
    main = [r for r in rows if not r["turn_id"].startswith("CTRL-")]
    anchors = [r for r in main if r["dependencies"]]
    comparable = [r for r in anchors if r["missing_visible_anchors"] is not None]
    labeled = [r for r in main if r["reference_ids"]]
    evidence = {}
    for stage in EVIDENCE_STAGES:
        have = [
            r["reference_spans"][stage]["value"]
            for r in labeled
            if r["reference_spans"][stage].get("value") is not None
        ]
        evidence[stage] = {
            "recorded_turns": len(have),
            "labeled_turns": len(labeled),
            "recorded_macro": mean(have) if have else None,
            "planned_macro_lower_bound": sum(have) / len(labeled) if labeled else None,
        }
    actual = [r for r in main if r["outcome"] != "not_attempted"]
    return {
        "main_planned": len(main),
        "main_attempted": len(actual),
        "outcomes": Counter(r["outcome"] for r in main),
        "error_stages": Counter(r["error_stage"] for r in main if r["error_stage"]),
        "clarifications_main": sum(r["outcome"] == "clarification_required" for r in main),
        "mandatory_clarification_route": {
            r["turn_id"]: r["outcome"] for r in rows if r["turn_id"].startswith("CTRL-")
        },
        "known_anchor_visibility": {
            **fraction(sum(not r["missing_visible_anchors"] for r in comparable), len(comparable)),
            "labeled_turns": len(anchors),
        },
        "plan_cutoff_disagreement": [
            r["turn_id"] for r in main if r["cutoff_matches_label"] is False
        ],
        "evidence_after_cutoff": [r["turn_id"] for r in main if r["evidence_after_label_cutoff"]],
        "evidence_macro": evidence,
        "observed_reference_gap_locations": Counter(
            location
            for row in labeled
            for location in (row["reference_gap_locations"] or {}).values()
        ),
        "stage_median_seconds": {
            name: median(times)
            for name in TRACE_STAGES
            if (times := [r["stage_seconds"][name] for r in actual if name in r["stage_seconds"]])
        },
        "whole_answer_dimensions": DIMENSIONS,
        "answer_quality_status": "awaits_anchored_rubric_review",
    }


def score_reviews(packets, verdicts):
    """Accept local, source-anchored assessments without calling a judge provider."""
    by_id = {p["turn_id"]: p for p in packets}
    reviews = {}
    for v in verdicts:
        key = v["turn_id"]
        p = by_id.get(key)
        if key in reviews or p is None or v["packet_sha256"] != p["packet_sha256"]:
            raise ValueError("unknown_duplicate_or_stale_conversation_verdict")
        if (
            type(v["strict_pass"]) is not bool
            or type(v["material_error"]) is not bool
            or not v["reason"].strip()
            or (v["strict_pass"] and (v["material_error"] or not p["actual_response"]))
        ):
            raise ValueError("invalid_conversation_verdict")
        dimensions = v["dimensions"]
        if set(dimensions) != set(DIMENSIONS):
            raise ValueError("missing_conversation_rubric_dimensions")
        evidence = {e["citation"]: e["text"] for e in p["runtime_evidence"]}
        for name, finding in dimensions.items():
            score = finding["score"]
            if not finding["reason"].strip() or (
                score is not None and (type(score) is not int or not 1 <= score <= 5)
            ):
                raise ValueError("invalid_conversation_dimension")
            quote = finding.get("answer_quote") or ""
            if (score is not None and not quote.strip()) or quote not in p["actual_response"]:
                raise ValueError("conversation_answer_excerpt_not_found")
            if any(
                not source["quote"].strip() or source["quote"] not in evidence.get(source["citation"], "")
                for source in finding.get("source_excerpts", [])
            ):
                raise ValueError("conversation_citation_excerpt_not_found")
            if name == "truthfulness" and v["material_error"] and score is not None and score > 2:
                raise ValueError("material_error_caps_truthfulness")
        categories = {"correct", "incorrect", "wrong_scope", "missing", "uncertain"}
        if (
            len(v["numeric_checks"]) != len(p["reference_and_criteria"]["numeric_checks"])
            or set(v["numeric_checks"]) - categories
        ):
            raise ValueError("invalid_conversation_numeric_verdicts")
        reviews[key] = v

    main = [p for p in packets if not p["turn_id"].startswith("CTRL-")]
    reviewed = [reviews[p["turn_id"]] for p in main if p["turn_id"] in reviews]
    scores = {
        name: [
            v["dimensions"][name]["score"]
            for v in reviewed
            if v["dimensions"][name]["score"] is not None
        ]
        for name in DIMENSIONS
    }
    return {
        "main_reviewed": len(reviewed),
        "main_planned": len(main),
        "strict_pass_reviewed": fraction(sum(v["strict_pass"] for v in reviewed), len(reviewed)),
        "confirmed_strict_pass_lower_bound": fraction(
            sum(v["strict_pass"] for v in reviewed), len(main)
        ),
        "scored_dimensions": {
            name: {"mean": mean(values) if values else None, "n": len(values)}
            for name, values in scores.items()
        },
        "required_numbers": sum(len(p["reference_and_criteria"]["numeric_checks"]) for p in main),
        "reviewed_numeric_checks": dict(Counter(x for v in reviewed for x in v["numeric_checks"])),
        "control_verdicts": {key: v for key, v in reviews.items() if key.startswith("CTRL-")},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--traces", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--prefix", default="")
    parser.add_argument("--verdicts", type=Path, help="Offline rubric verdict JSONL")
    parser.add_argument(
        "--observed-only",
        action="store_true",
        help="Use for historical subsets, never for a new full run",
    )
    args = parser.parse_args(argv)
    if not args.out.resolve().is_relative_to(ROOT / "reports/current") or args.out.exists():
        parser.error("choose a new private output directory under reports/current")
    if not args.traces.is_dir() or not re.fullmatch(r"[A-Za-z0-9-]*", args.prefix):
        parser.error("invalid trace path or prefix")
    manifest, labels, spans = review_labels()
    rubric = json.loads(RUBRIC.read_text())
    _, dialogues = runtime_schedule()
    rubric_identity = rubric_hash(rubric)
    rows, packets = [], []
    for dialogue in dialogues:
        for turn in dialogue["turns"]:
            path = args.traces / f"{args.prefix}{turn['turn_id']}.json"
            raw = path.read_bytes() if path.is_file() else None
            if raw is None and args.observed_only:
                continue
            row, packet = inspect_turn(turn, labels[turn["turn_id"]], spans, raw, rubric_identity)
            rows.append(row)
            packets.append(packet)
    if not any(r["outcome"] != "not_attempted" for r in rows):
        parser.error("no saved traces match the evaluation inputs")
    assessment = score_reviews(packets, read_jsonl(args.verdicts)) if args.verdicts else None
    write_jsonl(args.out / "stages.jsonl", rows)
    write_jsonl(args.out / "review_packets.jsonl", packets)
    atomic_json(
        args.out / "summary.json",
        {
            "dataset_version": manifest["version"],
            "dataset_review_status": manifest["review_status"],
            "reference_scoring": "exact annotated spans, alternative evidence requires manual review",
            **aggregate(rows),
            **(
                {"review": assessment, "answer_quality_status": "anchored_review_imported"}
                if assessment is not None
                else {}
            ),
        },
    )
    atomic_json(args.out / "rubric.json", rubric)
    print(f"Prepared {len(rows)} local stage records and answer review packets.")
