"""Offline review of committed conversation receipts. Never used by an agent."""

import json
import re
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from math import ceil, isfinite
from statistics import median

from finrag.agent.state import Outcome
from finrag.core.config import ROOT
from finrag.core.files import digest, read_jsonl
from finrag.evaluation.conversation_live import runtime_schedule
from finrag.evaluation.conversation_replay import LocalSourceReceipts, unique_rows
from finrag.evaluation.conversation_stages import RUBRIC, score_reviews
from finrag.evaluation.rubric import DIMENSIONS
from finrag.evaluation.supervisor_cases import audit


def committed(receipt, item, sequence):
    """Bind the durable response, trace and input. Never substitute a Writer draft."""
    turn, trace = receipt["turn"], receipt["trace"]
    request, observed = turn["input"], trace["inputs"]
    if (
        receipt["id"] != item["turn_id"]
        or turn["sequence"] != sequence
        or request["expected_revision"] != sequence - 1
        or not observed["turn_id"]
        or observed["turn_id"] != turn["id"]
        or not observed["conversation_id"]
        or observed["conversation_id"] != turn["conversation_id"]
        or item["message"] != request["raw_message"]
        or observed["raw_message"] != item["message"]
    ):
        raise ValueError("receipt_identity_mismatch")
    result = turn.get("result") or {}
    ok = turn["status"] == "completed" and not result.get("error_code")
    return {
        "actual_response": result.get("answer") or "",
        "actual_outcome": result.get("outcome"),
        "error": result.get("error_code") or (None if ok else turn["status"]),
        "cutoff": result.get("disclosure_as_of"),
        "runtime_evidence": trace.get("runtime_evidence") or [],
        "financial_values": [
            value
            for stage in trace["stages"]
            if stage["name"] == "financial_data"
            for value in (stage.get("outputs") or {}).get("values", [])
        ],
    }


def packets(dataset, receipts):
    """Build in chronological order after the run. Missing rows remain visible."""
    audit(dataset)
    _, groups = runtime_schedule(dataset)
    labels = unique_rows(read_jsonl(dataset / "labels.jsonl"), "dialogue_id")
    catalog = read_jsonl(dataset / "source_catalog.jsonl")
    corpus = LocalSourceReceipts(ROOT, catalog)
    spans = unique_rows(catalog, "id")
    for key, ref in corpus.refs.items():
        spans[key]["text"] = corpus.sources[key].text[ref.start : ref.end]
    pending = unique_rows(receipts, "id")
    seen_sessions, seen_runs, output = set(), set(), []
    for group in groups:
        items = labels[group["dialogue_id"]]["turns"]
        session, prefix = None, []
        for i, (item, label) in enumerate(zip(group["turns"], items, strict=True), 1):
            key = item["turn_id"]
            row = pending.pop(key, None)
            if row:
                current = row["turn"]["conversation_id"]
                run = row["trace"]["run_id"]
                if (
                    (session and current != session)
                    or (not session and current in seen_sessions)
                    or run in seen_runs
                ):
                    raise ValueError("invalid_dialogue_continuity")
                seen_sessions.add(current)
                seen_runs.add(run)
                session = current
                delivery = committed(row, item, i)
                if not run or (i == 1 and row["trace"]["inputs"].get("as_of") != group["as_of"]):
                    raise ValueError("invalid_run_or_initial_cutoff")
            else:
                delivery = {
                    "actual_response": "",
                    "actual_outcome": None,
                    "error": "missing_receipt",
                    "cutoff": None,
                    "runtime_evidence": [],
                    "financial_values": [],
                }
            packet = {
                "turn_id": key,
                "question": item["message"],
                "prefix": list(prefix),
                "reference_and_criteria": label,
                "reference_spans": [spans[k] for k in label["source_ids"]],
                "rubric_sha256": digest(RUBRIC.read_bytes()),
                "receipt_sha256": digest(json.dumps(row, sort_keys=True)),
                **delivery,
            }
            packet["packet_sha256"] = digest(json.dumps(packet, ensure_ascii=False, sort_keys=True))
            output.append(packet)
            prefix.append({"question": item["message"], "answer": packet["actual_response"]})
    if pending:
        raise ValueError("unplanned_receipt")
    return output


def reference_failure(packet, *, required):
    """Check delivered links against this turn. Entailment still requires review."""
    answer = packet["actual_response"]
    cited = set(re.findall(r"\[(E\d+)\]", answer))
    links = set(re.findall(r"\]\((https?://[^)\s]+)\)", answer))
    if not (cited or links):
        return "missing_reference" if required else None

    evidence = packet["runtime_evidence"]
    ids = Counter(e["citation"] for e in evidence)
    available = {
        e["citation"]
        for e in evidence
        if e["text"].strip() and e.get("source_url") and ids[e["citation"]] == 1
    }
    urls = {
        f"{o['source_url']}#{o['anchor']}"
        for v in packet["financial_values"]
        for o in v["operands"]
        if o.get("source_url") and o.get("anchor")
    }
    urls.update(e["source_url"] for e in evidence if e["citation"] in available)
    if cited - available or links - urls:
        return "unbound_reference"
    return None


def reviewed(packets, verdicts):
    """Score all planned answerable turns on the 0–100 scale with fixed denominators."""
    score_reviews(packets, verdicts)
    by_id = unique_rows(verdicts, "turn_id")
    if not packets or unique_rows(packets, "turn_id").keys() != by_id.keys():
        raise ValueError("incomplete_review")
    counts, failures, numbers = Counter(), Counter(), Counter()
    points, strict = defaultdict(Counter), Counter()
    for packet in packets:
        label = packet["reference_and_criteria"]
        v = by_id[packet["turn_id"]]
        expected = label["expected_outcome"]
        control = expected in {"clarify", "insufficient_evidence"}
        route = "control" if control else label["expected_route"]
        counts[route] += 1
        # A reasoned disclosure limit may be a direct or partial answer.
        allowed = {Outcome.ANSWERED, Outcome.PARTIAL}
        if expected == "clarify":
            allowed = {Outcome.CLARIFY}
        elif expected == "insufficient_evidence":
            allowed.add(Outcome.INSUFFICIENT)
        delivered = (
            bool(packet["actual_response"].strip())
            and not packet["error"]
            and packet["actual_outcome"] in allowed
        )
        if not delivered:
            failures["delivery"] += 1
        cutoff = date.fromisoformat(label["expected_as_of"])
        dates = [e["filed_at"] for e in packet["runtime_evidence"]]
        dates.extend(o["filed"] for x in packet["financial_values"] for o in x["operands"])
        unsafe = (
            any(date.fromisoformat(d) > cutoff for d in dates)
            or packet["cutoff"] != cutoff.isoformat()
        )
        if unsafe and delivered:
            failures["cutoff"] += 1
        problem = reference_failure(packet, required=not control) if delivered else None
        if problem:
            failures[problem] += 1
        if v["material_error"]:
            failures["material"] += 1
        checks = v["numeric_checks"]
        if not delivered and any(x != "missing" for x in checks):
            raise ValueError("undelivered_numeric_credit")
        numbers.update(checks)
        if v["strict_pass"]:
            if not delivered or unsafe or set(checks) - {"correct"}:
                raise ValueError("unsupported_strict_pass")
            if not problem:
                strict[route] += 1
        if control:
            if not v["strict_pass"]:
                failures["boundary"] += 1
            continue
        for name in DIMENSIONS:
            score = v["dimensions"][name]["score"]
            if delivered and score is None:
                raise ValueError("unscored_answer")
            points[route][name] += score if delivered else 0
    routes = ("data", "research", "mixed")
    if any(not counts[k] for k in (*routes, "control")):
        raise ValueError("missing_route_or_controls")
    strata = {k: {n: 20 * points[k][n] / counts[k] for n in DIMENSIONS} for k in routes}
    return {
        "dimensions": {n: sum(strata[k][n] for k in routes) / len(routes) for n in DIMENSIONS},
        "strata": strata,
        "planned": dict(counts),
        "strict": dict(strict),
        "numbers": dict(numbers),
        "failures": dict(failures),
    }


def metering(receipts, ledger):
    """Attribute billed tokens by provider reservation, including retries."""
    runs = unique_rows([{"run": r["trace"]["run_id"], "row": r} for r in receipts], "run")
    costs, tokens, seconds = Counter(), 0, []
    holds = unique_rows(
        [
            x
            for x in ledger
            if x["event"] == "reserve" and x.get("run_id") in runs and x["provider"] != "policy"
        ],
        "id",
    )
    settlements = unique_rows(
        [x for x in ledger if x["event"] == "settle" and x["id"] in holds], "id"
    )
    if settlements.keys() != holds.keys():
        raise ValueError("unsettled_reservation")
    for key, settlement in settlements.items():
        count = settlement["usage"]["total_tokens"]
        amount = Decimal(settlement["amount_usd"])
        if (
            type(count) is not int
            or count < 0
            or not amount.is_finite()
            or amount < 0
            or (amount and not count)
        ):
            raise ValueError("invalid_settlement")
        costs[holds[key]["run_id"]] += amount
        tokens += count
    for run, item in runs.items():
        row = item["row"]
        result = row["turn"]["result"]
        elapsed = row["wall"]
        if type(elapsed) not in {int, float} or not isfinite(elapsed) or elapsed <= 0:
            raise ValueError("invalid_wall_time")
        if (
            result["billing_unknown"] is not False
            or costs[run] != Decimal(row["usd"])
            or costs[run] != Decimal(result["usage"]["paid_known_usd"])
            or Decimal(result["usage"]["paid_unresolved_usd"])
        ):
            raise ValueError("unreconciled_billing")
        seconds.append(elapsed)
    if not seconds or not tokens:
        raise ValueError("missing_measurement")
    return {
        "tokens": tokens,
        "usd": str(sum(costs.values())),
        "p50": median(seconds),
        "p95": sorted(seconds)[ceil(len(seconds) * 0.95) - 1],
    }


def compare_panel(dataset, arms, ledger):
    """One cold or warm cohort. The frozen regression and operational gates remain separate."""
    if set(arms) != {"single", "released", "candidate"}:
        raise ValueError("missing_arm")
    reports, seen, conditions = {}, set(), arms["single"]["conditions"]
    if not all(conditions.get(k) for k in ("cache", "publication", "model", "retrieval", "limits")):
        raise ValueError("incomplete_conditions")
    for name, arm in arms.items():
        if arm["conditions"] != conditions:
            raise ValueError("unmatched_conditions")
        receipts = arm["receipts"]
        rows = packets(dataset, receipts)
        result = reviewed(rows, arm["verdicts"])
        if len(receipts) != len(rows):
            raise ValueError("incomplete_run")
        ids = {r["trace"]["run_id"] for r in receipts}
        if ids & seen:
            raise ValueError("reused_run")
        seen.update(ids)
        reports[name] = dict(result, resources=metering(receipts, ledger))
    candidate = reports["candidate"]
    scores, usage = candidate["dimensions"], candidate["resources"]
    checks = {n: score > 80 for n, score in scores.items()}
    checks["clean_delivery"] = not candidate["failures"]
    checks["numbers"] = set(candidate["numbers"]) == {"correct"}
    for name in ("single", "released"):
        checks[f"gain_vs_{name}"] = (
            sum(scores[n] > reports[name]["dimensions"][n] for n in DIMENSIONS) >= 3
        )
    for key in ("tokens", "p50", "p95"):
        checks[key] = usage[key] <= reports["single"]["resources"][key] * 1.20
    return {"checks": checks, "panel_gates_passed": all(checks.values()), "arms": reports}
