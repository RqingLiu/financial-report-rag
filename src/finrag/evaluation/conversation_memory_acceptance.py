"""Offline review and release-gate scoring for chronological memory benchmarks."""

import argparse
import json
import math
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from statistics import median
from uuid import uuid4

from finrag.agent.conversation_layers import key, registry_for, scope_key
from finrag.agent.state import BaselineRegistry, Conversation, ConversationTurn, TurnInput
from finrag.core.config import ROOT
from finrag.core.files import atomic_json, digest, read_jsonl, write_jsonl
from finrag.evaluation.answers import check_quote, fingerprint, numeric_result, require
from finrag.evaluation.conversation_stages import RUBRIC
from finrag.evaluation.rubric import DIMENSIONS, score_quality

DATASET = ROOT / "data/evaluation/conversation_memory_acceptance_draft"
OUTCOMES = {"answer": "answered", "clarify": "clarification_required", "source_unavailable": "insufficient_evidence"}
RECALL = {"recover_old_definition", "recover_latest_correction", "recover_scoped_default"}
REVIEWS = {"behavior_correct", "reason", "answer_quote", "material_error", "number", "quality"}
BASELINE_PROBES = {
    "save_named_amd", "save_named_micron", "save_scoped_default", "ambiguous_same_name",
    "resolve_selected_scope_no_write", "scope_disambiguates_name", "reject_post_cutoff_default",
    "recover_scoped_default", "temporary_override_preserves_default", "no_baseline_write",
}


def indexed(rows, field):
    result = {r[field]: r for r in rows}
    require(len(result) == len(rows), f"duplicate {field}")
    return result


def runtime_inputs(root):
    """Validate the user-message schedule without opening review labels or answer references."""
    manifest = json.loads((root / "manifest.json").read_text())
    path = root / "inputs.jsonl"
    require(digest(path.read_bytes()) == manifest["files"]["inputs.jsonl"], "input hash mismatch")
    dialogues = read_jsonl(path)
    ids = indexed(dialogues, "dialogue_id")
    require(len(ids) == manifest["dialogues"] and dialogues, "invalid dialogue count")
    for dialogue in dialogues:
        require(set(dialogue) == {"dialogue_id", "initial_as_of", "turns"}, "unexpected dialogue data")
        require(bool(re.fullmatch(r"H[0-9]{2,}", dialogue["dialogue_id"])), "invalid dialogue id")
        date.fromisoformat(dialogue["initial_as_of"])
        require(dialogue["turns"], "empty dialogue")
        for n, item in enumerate(dialogue["turns"], 1):
            require(set(item) == {"turn_id", "message"}, "unexpected turn data")
            require(item["turn_id"] == f"{dialogue['dialogue_id']}.T{n:02d}", "invalid turn sequence")
            TurnInput(client_key=item["turn_id"], expected_revision=n - 1, raw_message=item["message"])
    require(sum(len(d["turns"]) for d in dialogues) == manifest["turns"], "invalid turn count")
    return dialogues


def observe_schedule(factory, dialogues):
    """Execute one arm using the conversation service and each prior committed result."""
    owner_id = uuid4().hex
    for dialogue in dialogues:
        with factory(owner_id) as service:
            repo = service.repository
            c = repo.create(owner_id, date.fromisoformat(dialogue["initial_as_of"]))
            for item in dialogue["turns"]:
                message = TurnInput(
                    client_key=item["turn_id"], expected_revision=c.revision, raw_message=item["message"],
                    clarification_id=c.pending.id if c.pending else None,
                )
                turn = service.coordinator.submit(c.id, owner_id, message)
                c = repo.get(c.id, owner_id)
                yield {
                    "turn": turn.model_dump(mode="json"), "trace": service.traces.load(turn.id),
                    "conversation": c.model_dump(mode="json", exclude={"owner_id"}),
                }
                if turn.result is None or turn.result.billing_unknown or turn.result.outcome == "budget_exhausted":
                    return


def capture_observations(inputs, snapshots):
    """Project committed conversation API results into observations without reading labels."""
    scheduled = {
        t["turn_id"]: (dialogue["dialogue_id"], sequence, t["message"])
        for dialogue in inputs for sequence, t in enumerate(dialogue["turns"], 1)
    }
    sessions, last_sequence, aliases, observations = {}, {}, {}, {}
    for snapshot in snapshots:
        turn = ConversationTurn.model_validate(snapshot["turn"])
        trace = snapshot["trace"]
        ident = turn.input.client_key
        require(ident in scheduled and ident not in observations, f"{ident}: unexpected snapshot")
        dialogue, sequence, question = scheduled[ident]
        require(
            turn.sequence == sequence and turn.status == "completed" and turn.result is not None
            and turn.input.raw_message == question and turn.id not in aliases,
            f"{ident}: committed turn does not match the schedule",
        )
        if dialogue not in sessions:
            require(turn.conversation_id not in sessions.values(), f"{ident}: reused conversation")
            sessions[dialogue] = turn.conversation_id
        require(
            sessions[dialogue] == turn.conversation_id and last_sequence.get(dialogue, 0) < sequence,
            f"{ident}: changed conversation or snapshots out of order",
        )
        last_sequence[dialogue] = sequence
        mode = turn.result.observation_mode
        identity = trace["inputs"]
        require(
            trace["query_id"] == identity["turn_id"] == turn.id
            and identity["conversation_id"] == turn.conversation_id
            and identity["raw_message"] == question
            and mode == trace["observation_mode"],
            f"{ident}: turn and trace identities differ",
        )
        stages = {
            stage["name"]: stage for stage in trace["stages"]
            if stage["name"] in {"conversation_prepare", "conversation_commit"}
        }
        before = stages["conversation_prepare"]["inputs"]["state_before"]
        commit = stages["conversation_commit"]["outputs"]
        after = commit["state_after"]
        require(
            before["id"] == after["id"] == turn.conversation_id
            and before["revision"] == turn.input.expected_revision == sequence - 1
            and after["revision"] == sequence and commit["status"] == "completed"
            and stages["conversation_commit"]["status"] == "ok",
            f"{ident}: invalid state transition",
        )
        prior = Conversation.model_validate({**before, "owner_id": "capture"})
        current = Conversation.model_validate({**after, "owner_id": "capture"})
        scope = turn.input.scope_patch.apply(prior.scope)
        effective = (trace.get("conversation_cutoff") or {}).get("effective_as_of")
        planned_cutoff = (trace.get("plan") or {}).get("as_of")
        committed_cutoff = turn.result.disclosure_as_of
        known_cutoffs = {str(c) for c in (effective, planned_cutoff, committed_cutoff) if c}
        require(len(known_cutoffs) <= 1, f"{ident}: conflicting effective cutoffs")
        intent = turn.result.resolved_intent
        used = set(intent.history_source_turn_ids) if intent else set()
        if intent and intent.comparison_source_turn_id:
            used.add(intent.comparison_source_turn_id)
        # The general result source list includes visible inputs. Only use explicit provenance.
        sources = sorted(
            case for runtime_id, (family, prior_seq, case) in aliases.items()
            if runtime_id in used and family == dialogue and prior_seq < sequence
        )
        aliases[turn.id] = (dialogue, sequence, ident)
        projected = {
            "turn_id": ident, "runtime_turn_id": turn.id, "query": question,
            "outcome": turn.result.outcome, "answer": turn.result.answer,
            "as_of": next(iter(known_cutoffs), str(scope.as_of or before["default_as_of"])),
            "source_turn_ids": sources, "evidence": trace.get("runtime_evidence", []),
            "observation_mode": mode, "trace_sha256": fingerprint(trace),
            "memory_policy": trace.get("conversation_memory_policy"),
            "usage": turn.result.usage, "duration_seconds": turn.result.duration_seconds,
            "error_code": turn.result.error_code,
            "baseline_before": registry_for(prior).model_dump(mode="json"),
            "baseline_after": registry_for(current).model_dump(mode="json"),
        }
        observations[ident] = projected
    return [observations[ident] for ident in scheduled if ident in observations]


def review_material(root, observations):
    manifest = json.loads((root / "manifest.json").read_text())
    for name, sha in manifest["files"].items():
        require(digest((root / name).read_bytes()) == sha, f"dataset file changed: {name}")
    turns = [turn for dialogue in runtime_inputs(root) for turn in dialogue["turns"]]
    messages = indexed(turns, "turn_id")
    labels = indexed(read_jsonl(root / "labels.jsonl"), "turn_id")
    source_catalog = indexed(read_jsonl(root / "source_catalog.jsonl"), "source_id")
    documents = indexed(
        read_jsonl(ROOT / "data/sources.jsonl") + read_jsonl(ROOT / "data/generalization/sources.jsonl"),
        "id",
    )
    observed = indexed(observations, "turn_id")
    require(set(messages) == set(labels) and set(observed) <= set(messages), "unexpected turn IDs")

    rows = []
    previous, user_history = {}, {}
    for turn_id, original in messages.items():
        label, row = labels[turn_id], observed.get(turn_id)
        dialogue = turn_id.split(".T", 1)[0]
        prefix = user_history.setdefault(dialogue, [])
        prior_user_messages = list(prefix)
        prefix.append(original)
        if row is None:
            rows.append((turn_id, label, None, None))
            continue
        require(row["query"] == original["message"], f"{turn_id}: original question mismatch")
        before = BaselineRegistry.model_validate(row["baseline_before"])
        after = BaselineRegistry.model_validate(row["baseline_after"])
        earlier = turn_id.endswith(".T01")
        chain_ok = (not before.entries and not before.defaults) if earlier else previous.get(dialogue) == before
        previous[dialogue] = after
        evidence = list(indexed(row["evidence"], "citation").values())
        cutoff = date.fromisoformat(label["expected_as_of"])
        actual_cutoff = date.fromisoformat(row["as_of"])
        attached = set(re.findall(r"\[(E\d+)\]", row["answer"]))
        cells = (label.get("number_check") or {}).get("cells", [])
        expected_issuers = {source_catalog[cell["source"]]["ticker"] for cell in cells}
        invalid_sources, future = [], []
        for excerpt in evidence:
            filing = documents.get(excerpt["document_id"])
            if filing is None or excerpt["filed_at"] != filing["filed_at"] or (
                excerpt["citation"] in attached and expected_issuers
                and filing["ticker"] not in expected_issuers
            ):
                invalid_sources.append(excerpt["citation"])
            if filing and date.fromisoformat(filing["filed_at"]) > cutoff:
                future.append(excerpt["citation"])
        unknown = sorted(attached - {e["citation"] for e in evidence})
        state_ok = baseline_transition(
            label, before, after, source_catalog, documents, row.get("runtime_turn_id"),
        )
        checks = {
            "outcome": row["outcome"] == OUTCOMES[label["expected_outcome"]],
            "cutoff": actual_cutoff == cutoff and not future,
            "chronology": chain_ok,
            "stable_baseline": state_ok,
            "citations": not (unknown or invalid_sources)
            and (label["expected_outcome"] != "answer" or bool(attached)),
            "anchors": set(label["depends_on"]) <= set(row["source_turn_ids"])
            if label["behavior"] in RECALL else True,
        }
        packet = {
            "id": turn_id, "query": row["query"], "answer": row["answer"], "evidence": evidence,
            "prior_user_messages": prior_user_messages,
            "reference_sources": {cell["source"]: source_catalog[cell["source"]] for cell in cells},
            "status": "generated" if checks["outcome"] and label["expected_outcome"] == "answer"
            and row["answer"].strip() else "unscored_outcome",
            "rubric": label, "checks": checks, "future_evidence": future,
            "unknown_citations": unknown, "invalid_sources": invalid_sources,
            "cutoff_expanded": actual_cutoff > cutoff,
            "observation_sha256": fingerprint(row),
        }
        packet["packet_hash"] = fingerprint(packet)
        rows.append((turn_id, label, row, packet))
    return manifest, rows


def baseline_transition(label, before, after, sources, documents, runtime_turn_id):
    expected = label.get("baseline_write")
    if expected is None:
        return before == after
    created = set(after.entries) - set(before.entries)
    if (
        len(created) != 1 or any(after.entries.get(k) != v for k, v in before.entries.items())
    ):
        return False
    new_id = next(iter(created))
    entry = after.entries[new_id]
    basis = entry.basis
    source = sources[expected["source"]]
    filing = documents.get(basis.source_document_id)
    if (
        basis.ticker != source["ticker"] or basis.base_fiscal_year != expected["year"]
        or key(basis.metric) not in {key(metric) for metric in expected["metric_names"]}
        or key(basis.business_scope) not in {key(scope) for scope in expected["business_scopes"]}
        or key(basis.presentation) != "reported" or entry.name != expected["name"]
        or key(entry.currency) != "usd" or key(basis.unit) != "usd million"
        or not filing or filing["ticker"] != basis.ticker
        or filing["filed_at"] > label["expected_as_of"]
        or entry.confirmed_in_turn_id != runtime_turn_id or not entry.source_pin
        or entry.source_pin.document_id != basis.source_document_id
        or entry.source_pin.document_hash != filing["sha256"] or bool(entry.superseded_by)
    ):
        return False
    defaults = dict(before.defaults)
    if expected["default"]:
        defaults[scope_key(basis, entry.currency)] = new_id
    return after.defaults == defaults


def numeric_diagnostic(review, label, answer):
    published = label.get("number_check")
    if published is None:
        require(review["number"] is None, "unexpected numeric verdict")
        return None
    if review["number"] is None:
        return {"status": "missing"}
    value = published["expected_usd_million"]
    check = {
        "unit": "USD_million", "expected": value, "exact_decimal": value,
        "tolerance": {"normal_abs": "0", "minor_precision_abs": "0"}, "decimal_places": 0,
    }
    result = numeric_result(review["number"], check, answer)
    if published["operator"] == "abs" and result["status"] == "material_error" and "observed" in result:
        signed = str(-Decimal(value))
        alternative = numeric_result(
            review["number"], {**check, "expected": signed, "exact_decimal": signed}, answer,
        )
        if alternative["status"] in {"correct", "correct_rounded"}:
            result = {**alternative, "sign_convention": "reported_expense"}
    return result


def assess(manifest, packets, reviews, rubric, *, mode, live_provenance=False):
    declared = {"live_candidate", "mock_fixture"}
    require(mode in declared, "unknown run evidence mode")
    reviewed = indexed(reviews, "id")
    required = {tid for tid, _, row, _ in packets if row is not None and row["answer"].strip()}
    require(set(reviewed) == required, "reviews must match all delivered responses, including controls")
    quality_packets, quality_verdicts, diagnostics, results = [], [], [], []
    denominators = {"answer": 0, "numeric": 0, "control": 0, "baseline": 0, "history": 0}
    successes = {k: 0 for k in denominators}
    for tid, label, row, packet in packets:
        answerable = label["expected_outcome"] == "answer"
        groups = {"answer" if answerable else "control"}
        if label.get("number_check"):
            groups.add("numeric")
        if label["behavior"] in BASELINE_PROBES:
            groups.add("baseline")
        if label["behavior"] in RECALL:
            groups.add("history")
        for k in groups:
            denominators[k] += 1
        review = reviewed.get(tid)
        result = {
            "turn_id": tid, "attempted": row is not None, "groups": sorted(groups),
            "outcome": row["outcome"] if row else None,
            "duration_seconds": row.get("duration_seconds") if row else None,
        }
        inspected = packet["checks"] if packet else {}
        hard_failure = bool(packet and (
            packet["cutoff_expanded"] or packet["future_evidence"]
            or packet["unknown_citations"] or packet["invalid_sources"]
            or not inspected["stable_baseline"] or not inspected["chronology"]
        ))
        if review:
            require(review["packet_hash"] == packet["packet_hash"], f"{tid}: stale review")
            require(REVIEWS <= review.keys(), f"{tid}: incomplete review")
            require(type(review["behavior_correct"]) is bool and type(review["material_error"]) is bool,
                    f"{tid}: review flags must be boolean")
            require(isinstance(review["reason"], str) and review["reason"].strip(), f"{tid}: missing review reason")
            check_quote(review["answer_quote"], row["answer"])
            number = numeric_diagnostic(review, label, row["answer"])
            hard_failure |= review["material_error"] or bool(number and number["status"] == "material_error")
            if packet["status"] == "generated":
                require(isinstance(review["quality"], dict), f"{tid}: missing five-dimensional review")
                quality_packets.append(packet)
                quality_verdicts.append(review["quality"])
                diagnostics.append({
                    "id": tid, "evidence_after_cutoff": packet["future_evidence"],
                    "evidence_outside_confirmed_document": [],
                    "numbers": [number] if number else [],
                    "material_errors": [{"status": "present"}] if review["material_error"] else [],
                    "observations": [],
                })
            else:
                require(review["quality"] is None, f"{tid}: quality must be null for non-answer outcomes")
            behavior_pass = all(inspected.values()) and review["behavior_correct"] and not hard_failure
            numeric_pass = bool(number and number["status"] in {"correct", "correct_rounded"})
            for k in groups - {"numeric"}:
                successes[k] += int(behavior_pass and ("numeric" not in groups or numeric_pass))
            successes["numeric"] += int("numeric" in groups and behavior_pass and numeric_pass)
            result.update(number=number, behavior_pass=behavior_pass, review_reason=review["reason"])
        else:
            result["behavior_pass"] = False
        result.update(
            checks=inspected, hard_failure=hard_failure,
            cutoff_expanded=packet["cutoff_expanded"] if packet else False,
            future_evidence=packet["future_evidence"] if packet else [],
            unknown_citations=packet["unknown_citations"] if packet else [],
            invalid_sources=packet["invalid_sources"] if packet else [],
        )
        results.append(result)

    quality = score_quality(quality_packets, diagnostics, quality_verdicts, rubric)
    for result in results:
        verdict = quality["by_question"].get(result["turn_id"])
        if verdict:
            result["quality"] = verdict
    require(denominators["answer"] > 0, "empty answerable cohort")
    raw_means = {
        name: 20 * sum(
            row["score"] or 0
            for review in quality["by_question"].values()
            for row in review["dimensions"]
            if row["id"] == name
        ) / denominators["answer"]
        for name in DIMENSIONS
    }
    behavior_rates = {k: successes[k] / denominators[k] if denominators[k] else None for k in denominators}
    confirmed = manifest["status"] == "reviewed_acceptance"
    evidence_ok = mode == "live_candidate" and confirmed and live_provenance and all(
        row is not None and row.get("observation_mode") == "live_conversation"
        and re.fullmatch(r"[0-9a-f]{64}", row.get("trace_sha256", ""))
        and row.get("usage") and not row.get("error_code")
        and not Decimal(row["usage"]["paid_unresolved_usd"])
        for _, _, row, _ in packets
    )
    ready = (
        evidence_ok and all(v >= 80 for v in raw_means.values())
        and all(rate is not None and rate >= .8 for rate in behavior_rates.values())
        and not any(r["hard_failure"] for r in results)
        and successes["control"] == denominators["control"]
    )
    usage = [row["usage"] for _, _, row, _ in packets if row and row.get("usage")]
    timings = sorted(r["duration_seconds"] for r in results if r["duration_seconds"] is not None)
    return {
        "evidence_mode": mode, "dataset_status": manifest["status"], "release_ready": ready,
        "rubric_version": quality["rubric_version"], "rubric_hash": quality["rubric_hash"],
        "dataset_files": manifest["files"],
        "scheduled_turns": len(packets), "scored_answers": len(quality_packets),
        "dimensions_out_of_100": {k: round(v, 2) for k, v in raw_means.items()},
        "behavior": {k: {"passed": successes[k], "total": denominators[k], "rate": behavior_rates[k]}
                     for k in denominators},
        "accounting": {
            "observed_turns": len(usage),
            "provider_calls": sum(row.get("provider_calls", 0) for row in usage),
            "known_usd": str(sum((Decimal(row["paid_known_usd"]) for row in usage), Decimal(0))),
            "unresolved_usd": str(sum(
                (Decimal(row["paid_unresolved_usd"]) for row in usage), Decimal(0)
            )),
        },
        "latency": {
            "observed_turns": len(timings),
            "p50_seconds": median(timings) if timings else None,
            "p95_seconds": timings[math.ceil(len(timings) * .95) - 1] if timings else None,
        },
        "turns": results,
    }


def compare_pair(window, summary):
    require(window.get("arm") == "window" and summary.get("arm") == "summary", "invalid arm assignment")
    require(
        window.get("live_run_sha256") and window["live_run_sha256"] == summary.get("live_run_sha256")
        and window["dataset_files"] == summary["dataset_files"]
        and window["rubric_hash"] == summary["rubric_hash"],
        "scores must come from the same reviewed live run, dataset and rubric",
    )
    first, second = window["turns"], summary["turns"]
    require([r["turn_id"] for r in first] == [r["turn_id"] for r in second], "mismatched paired turns")
    require(
        {k: v["total"] for k, v in window["behavior"].items()}
        == {k: v["total"] for k, v in summary["behavior"].items()},
        "mismatched behavior denominators",
    )

    def delta(left, right):
        return round(right - left, 3) if left is not None and right is not None else None

    def scores(row):
        return {entry["id"]: entry["score"] or 0 for entry in row.get("quality", {}).get("dimensions", [])}

    turns = []
    for a, b in zip(first, second, strict=True):
        require(a["groups"] == b["groups"], "mismatched per-turn rubric groups")
        sa, sb = scores(a), scores(b)
        changes = {name: sb.get(name, 0) - sa.get(name, 0) for name in DIMENSIONS}
        turns.append({
            "turn_id": a["turn_id"], "window_outcome": a["outcome"], "summary_outcome": b["outcome"],
            "window_behavior_pass": a["behavior_pass"], "summary_behavior_pass": b["behavior_pass"],
            "window_hard_failure": a["hard_failure"], "summary_hard_failure": b["hard_failure"],
            "dimension_deltas_1_to_5": changes if "answer" in a["groups"] else {},
            "seconds_delta": delta(a["duration_seconds"], b["duration_seconds"]),
        })
    return {
        "live_run_sha256": window["live_run_sha256"], "turns": turns,
        "summary_passes_release_gate": summary["release_ready"],
        "dimension_delta_out_of_100": {
            k: delta(window["dimensions_out_of_100"][k], summary["dimensions_out_of_100"][k])
            for k in DIMENSIONS
        },
        "behavior_pass_count_delta": {
            k: summary["behavior"][k]["passed"] - v["passed"] for k, v in window["behavior"].items()
        },
        "latency_delta_seconds": {
            k: delta(window["latency"][k], summary["latency"][k]) for k in ("p50_seconds", "p95_seconds")
        },
        "cost_delta_usd": str(
            Decimal(summary["accounting"]["known_usd"]) - Decimal(window["accounting"]["known_usd"])
        ),
        "provider_calls_delta": summary["accounting"]["provider_calls"] - window["accounting"]["provider_calls"],
        "summary_behavior_regressions": [
            r["turn_id"] for r in turns if r["window_behavior_pass"] and not r["summary_behavior_pass"]
        ],
        "summary_new_hard_failures": [
            r["turn_id"] for r in turns if not r["window_hard_failure"] and r["summary_hard_failure"]
        ],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode", choices=("preflight", "environment", "capture", "prepare", "score", "compare", "run-live"),
    )
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--snapshots", type=Path)
    parser.add_argument("--observations", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reviews", type=Path)
    parser.add_argument("--window-scores", type=Path)
    parser.add_argument("--summary-scores", type=Path)
    parser.add_argument("--evidence-mode", choices=("live_candidate", "mock_fixture"), default="mock_fixture")
    parser.add_argument("--run-manifest", type=Path)
    parser.add_argument("--arm", choices=("window", "summary"))
    parser.add_argument("--config", type=Path)
    parser.add_argument("--continue-from", type=Path)
    parser.add_argument("--batch-cap", type=Decimal)
    parser.add_argument("--shared-stop", type=Decimal)
    parser.add_argument("--authorization-usd", type=Decimal)
    parser.add_argument("--authorized-live", action="store_true")
    args = parser.parse_args(argv)
    if args.mode == "environment":
        from finrag.evaluation.conversation_memory_run import environment_preflight

        atomic_json(args.output, environment_preflight(args.dataset, args.config))
        return
    if args.mode == "compare":
        if not args.window_scores or not args.summary_scores:
            parser.error("compare requires --window-scores and --summary-scores")
        atomic_json(args.output, compare_pair(
            json.loads(args.window_scores.read_text()), json.loads(args.summary_scores.read_text()),
        ))
        return
    if args.mode == "run-live":
        from finrag.evaluation.conversation_memory_run import run_approved

        if not args.authorized_live or not all(
            value is not None and value.is_finite() and value > 0
            for value in (args.batch_cap, args.shared_stop, args.authorization_usd)
        ):
            parser.error("run-live requires explicit authorization and three positive spending caps")
        if args.shared_stop > args.authorization_usd - Decimal("0.10"):
            parser.error("shared-stop must leave the project's USD 0.10 legacy embedding allowance")
        run_approved(
            args.dataset, args.output, args.config, args.batch_cap, args.shared_stop, args.authorization_usd,
            continue_from=args.continue_from,
        )
        return
    if args.mode == "preflight":
        diagnostics = [{
            "dialogue": dia["dialogue_id"], "initial_as_of": dia["initial_as_of"],
            "ordered_turns": [item["turn_id"] for item in dia["turns"]],
        } for dia in runtime_inputs(args.dataset)]
        atomic_json(args.output, {"model_requests": 0, "dialogues": diagnostics})
        return
    if args.mode == "capture":
        if args.snapshots is None:
            parser.error("capture requires --snapshots")
        write_jsonl(args.output, capture_observations(
            runtime_inputs(args.dataset), read_jsonl(args.snapshots)
        ))
        return
    if args.observations is None:
        parser.error(f"{args.mode} requires --observations")
    manifest, packets = review_material(args.dataset, read_jsonl(args.observations))
    if args.mode == "prepare":
        write_jsonl(args.output, (p for _, _, _, p in packets if p is not None))
    else:
        if args.reviews is None:
            parser.error("score requires --reviews")
        rubric = json.loads(RUBRIC.read_text())
        live_provenance = False
        if args.run_manifest:
            if not args.arm:
                parser.error("--run-manifest requires --arm")
            run = json.loads(args.run_manifest.read_text())
            artifact = run.get("artifacts", {}).get(args.arm, {})
            live_provenance = bool(
                run.get("execution") == "live_provider" and run.get("status") == "completed"
                and run.get("dataset_files") == manifest["files"]
                and run.get("rubric_sha256") == digest(RUBRIC.read_bytes())
                and artifact.get("captured") == len(packets)
                and artifact.get("observations_sha256") == digest(args.observations.read_bytes())
                and all(row and row.get("memory_policy") == args.arm for _, _, row, _ in packets)
            )
        report = assess(
            manifest, packets, read_jsonl(args.reviews), rubric, mode=args.evidence_mode,
            live_provenance=live_provenance,
        )
        if live_provenance and args.evidence_mode == "live_candidate":
            report["arm"] = args.arm
            report["live_run_sha256"] = digest(args.run_manifest.read_bytes())
        atomic_json(args.output, report)
