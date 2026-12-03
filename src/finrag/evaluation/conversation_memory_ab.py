"""Offline chronological A/B for the multi-baseline and on-demand history policies."""

import argparse
import json
import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from psycopg import sql

from finrag.agent.conversation import ConversationCoordinator, prepare_research_turn
from finrag.agent.conversation_layers import (
    HistoryNeed,
    SummaryAnchor,
    SummaryReceipt,
    baseline_candidates,
    bound_recent_context,
    clarification_options,
    registry_for,
    resolve_history,
    scope_key,
    select_baselines,
)
from finrag.agent.planner import ConfirmedContext
from finrag.agent.policy import RunControl, RunPolicy, bind_control
from finrag.agent.state import (
    BaselineMutation,
    ComparisonBasis,
    EvidenceRef,
    PendingClarification,
    PresentationCitation,
    ResolvedIntent,
    SavedBaseline,
    ScopePatch,
    TurnInput,
    TurnResult,
)
from finrag.core.config import ROOT, settings
from finrag.core.files import atomic_json, digest, read_jsonl, write_jsonl
from finrag.ingestion.chunk import token_count
from finrag.serving.conversations import ConversationRepository

DATASET = ROOT / "data/evaluation/conversation_memory_long_draft"


@dataclass(frozen=True)
class Point:
    source: str
    year: int
    value: Decimal
    unit: str = "USD million"


class FilingReceipts:
    """Use verified local source rows, with no model client and no reference answers."""

    def __init__(self, bundle):
        self.sources = {row["source_id"]: row for row in read_jsonl(bundle / "source_catalog.jsonl")}
        self.blocks = {}
        for source in self.sources.values():
            doc = source["document_id"]
            raw = ROOT / "data/raw" / f"{doc}.html"
            if not raw.is_file():
                raw = ROOT / "data/generalization/raw" / f"{doc}.html"
            if digest(raw.read_bytes()) != source["sha256"]:
                raise ValueError("source_filing_hash_mismatch")
            if not source["spans"]:
                continue
            if doc not in self.blocks:
                rel = f"{doc}.blocks.jsonl"
                path = next(
                    ROOT / folder / rel
                    for folder in ("data/processed", "data/generalization/processed")
                    if (ROOT / folder / rel).is_file()
                )
                self.blocks[doc] = {b["id"]: b for b in read_jsonl(path)}
            for span in source["spans"]:
                block = self.blocks[doc][span["block_id"]]
                if (
                    (block["start"], block["end"]) != (span["start"], span["end"])
                    or digest(block["text"]) != span["span_sha256"]
                ):
                    raise ValueError("source_span_hash_mismatch")

    def table(self, source_id):
        source = self.sources[source_id]
        (table,) = [
            b for span in source["spans"]
            if (b := self.blocks[source["document_id"]][span["block_id"]])["kind"] == "table"
        ]
        return table

    def points(self, spec):
        source, row = spec["source"], spec["row"]
        lines = self.table(source)["text"].splitlines()
        years = list(dict.fromkeys(int(y) for y in re.findall(r"\b20\d{2}\b", " ".join(lines[:2]))))
        (cells,) = [line.split("|")[1:] for line in lines if line.split("|")[0].strip() == row]
        values = []
        for cell in cells:
            value = cell.strip().replace(",", "").replace(" ", "")
            if re.fullmatch(r"(?:\d+(?:\.\d+)?|\(\d+(?:\.\d+)?\))", value):
                values.append(Decimal("-" + value[1:-1] if value.startswith("(") else value))
        if len(years) != len(values) or not set(spec["years"]) <= set(years):
            raise ValueError("source_table_dated_columns_mismatch")
        positions = dict(zip(years, values, strict=True))
        return [Point(source, y, positions[y]) for y in spec["years"]]

    def equity_dividend(self, spec):
        statement = self.table(spec["source"])["text"]
        final = statement.rsplit(spec["after"], 1)[1].split(spec["before"], 1)[0]
        (amount,) = re.findall(r"Cash dividends declared and paid \(\$ ([\d.]+) per common share\)", final)
        return Point(spec["source"], spec["year"], Decimal(amount), "USD/share")

    def pin(self, source_id):
        s = self.sources[source_id]
        table = self.table(source_id)
        return PresentationCitation(
            document_id=s["document_id"], document_hash=s["sha256"],
            publication_id=digest(json.dumps(s, sort_keys=True)), chunk_id=table["id"],
            spans=[{"block_id": table["id"], "start": table["start"], "end": table["end"]}],
        )

    def evidence(self, turn, points, as_of):
        results = {}
        for p in points:
            association = (p.source, p.year, p.unit)
            if association in results:
                continue
            s = self.sources[p.source]
            pin = self.pin(p.source)
            if date.fromisoformat(s["filed_at"]) > as_of:
                raise ValueError("post_cutoff_filing_body")
            span = pin.spans[0]
            results[association] = EvidenceRef(
                id=f"E{len(results) + 1}", source_turn_id=turn.id, document_id=s["document_id"],
                accession=s["accession"], document_hash=pin.document_hash,
                publication_id=pin.publication_id, filed_at=s["filed_at"], block_id=span.block_id,
                chunk_id=pin.chunk_id, start=span.start, end=span.end, report_fy=s["fiscal_year"],
                actual_period=f"FY{p.year}", unit=p.unit, currency="USD", basis="reported",
                validation_version="offline-local-hash-v1",
            )
        return list(results.values())


class MemoryPorts:
    """Identical offline intent and answer ports for both arms. Only summary access differs."""

    def __init__(self, repo, owner, book, intents, summaries, arm):
        self.repo, self.owner, self.book = repo, owner, book
        self.intents, self.summaries, self.arm = intents, summaries, arm

    def fixed(self, turn):
        event = self.intents[turn.input.client_key]
        if event["question_sha256"] != digest(turn.input.raw_message):
            raise ValueError("stale_intent_receipt")
        return event

    def prepare(self, c, turn):
        event = self.fixed(turn)
        history = self.repo.recent_history(c.id, self.owner, before=turn.sequence)
        prepared = prepare_research_turn(c, turn, history)
        requirement = HistoryNeed.model_validate(event["history"]) if "history" in event else None
        projection, retained = bound_recent_context(prepared.planning_context)
        visible = {entry.turn_id for entry in projection.recent_users}
        if requirement and requirement.recent_anchor_id not in visible:
            requirement = requirement.model_copy(update={"recent_anchor_id": None})
        older_rows = None

        def older(before):
            nonlocal older_rows
            if older_rows is None:
                older_rows = self.repo.recent_history(c.id, self.owner, before=before, limit=100)
            return older_rows

        def receipt(through):
            fixed = self.summaries.get(turn.input.client_key.split(".")[0])
            if not fixed:
                return None
            rows = {t.input.client_key: t for t in older(through + 1)}
            return SummaryReceipt(
                through_sequence=fixed["through_sequence"],
                anchors=[
                    SummaryAnchor(
                        turn_id=rows[a["client_key"]].id if a["client_key"] in rows else "missing",
                        supersedes=[rows[k].id if k in rows else "missing" for k in a.get("supersedes", [])],
                        excerpt=a["excerpt"],
                        **{k: fixed[k] for k in ("ticker", "field", "topic")},
                    )
                    for a in fixed["anchors"]
                ],
            )

        decision = resolve_history(
            turn, history, requirement,
            summary=receipt if self.arm == "B" else None,
            older=older if self.arm == "B" else None,
            available_summary_tokens=min(600, 2000 - retained),
        )
        markers = [decision.anchor_id] if decision.anchor_id else []
        return replace(
            prepared, history_decision=decision, planning_context=projection,
            memory=prepared.memory.model_copy(update={
                "policy_id": "layered-" + self.arm,
                "source_turn_ids": [*(entry.turn_id for entry in projection.recent_users), *markers],
                "text": decision.excerpt or "",
            }),
        )

    def clarify(self, turn, reason, choices=(), *, field="baseline"):
        options = clarification_options(choices)
        prompts = {
            "formula": "请确认之前讨论的公式包含哪些项目。",
            "metric": "请确认你指的是之前讨论的哪项指标。",
        }
        question = "这次按哪个基准比较？" + "、".join(options) if options else prompts.get(
            field, "请说明要比较的公司、指标或基准名称。"
        )
        return TurnResult(
            outcome="clarification_required", answer=question, route="clarify", reason=reason,
            layered_memory=True, pending_action="replace", pending=PendingClarification(
                id="memory-" + turn.id, originating_turn_id=turn.id,
                scope_revision=turn.input.expected_revision + 1,
                unresolved_fields=[field], question=question,
                options=list(options), baseline_options=options,
            ),
        )

    def __call__(self, prepared, turn, trace, control):
        control.check()
        event = self.fixed(turn)
        c = self.repo.get(turn.conversation_id, self.owner)
        registry, memory = registry_for(c), prepared.history_decision
        with trace.stage("layered_memory_resolution", {"window": 2}) as stage:
            result, details = self.execute(prepared, turn, c, registry, memory, event)
            stage["outputs"] = {
                **details, "history": memory.model_dump(mode="json"),
                "projected_summary_proxy_tokens": token_count(memory.excerpt) if memory.excerpt else 0,
            }
            return result

    def execute(self, prepared, turn, c, registry, memory, event):
        if memory.route == "clarify":
            return self.clarify(turn, memory.reason, field=event["history"]["field"]), {
                "decision": memory.reason,
            }
        as_of = prepared.request.as_of
        points, numbers, details = [], [], {"decision": "current_or_recent"}
        metric = None
        if event.get("filing"):
            s = self.book.sources[event["filing"]]
            if date.fromisoformat(s["filed_at"]) <= as_of:
                raise ValueError("unexpected_eligible_filing_receipt")
            answer = f"该份 10-K 在 {s['filed_at']} 提交，晚于 {as_of}，当日不能使用。"
            return TurnResult(
                outcome="answered", answer=answer, layered_memory=True, route="reuse_evidence",
                reason="document_ineligible", pending_action="clear",
            ), {"decision": "document_ineligible", "filed_at": s["filed_at"]}
        if event.get("checks"):
            for request in event["checks"]:
                got = self.book.points(request)
                points.extend(got)
                numbers.extend(abs(p.value) if event.get("positive") else p.value for p in got)
            metric = event["checks"][0]["row"]
        if event.get("equity"):
            p = self.book.equity_dividend(event["equity"])
            points.append(p)
            numbers.append(p.value)
            metric = "dividend per share"
        if event.get("delta"):
            read = event["delta"]
            (current,) = self.book.points(read)
            if event.get("once"):
                (old,) = self.book.points(event["once"])
                points.append(old)
                numbers.append(current.value - old.value)
                details.update(decision="use_once", baseline_years=[old.year])
            else:
                request = event["select"]
                names = request["names"]
                allowed = None
                if event.get("resume"):
                    if (
                        c.pending is None or c.pending.id != turn.input.clarification_id
                        or not c.pending.baseline_options
                    ):
                        return self.clarify(turn, "missing_baseline_clarification"), {
                            "decision": "missing_baseline_clarification"
                        }
                    allowed = set(c.pending.baseline_options.values())
                candidates = baseline_candidates(registry, **request["basis"])
                state, selected = select_baselines(registry, candidates, names=names, allowed_ids=allowed)
                if state != "baseline_selected":
                    return self.clarify(turn, state, selected), {"decision": state}
                for old in selected:
                    if old.source_pin != self.book.pin(read["source"]):
                        return self.clarify(turn, "source_pin_changed"), {"decision": "source_pin_changed"}
                    if date.fromisoformat(self.book.sources[read["source"]]["filed_at"]) > as_of:
                        return self.clarify(turn, "source_pin_ineligible"), {"decision": "source_pin_ineligible"}
                    (point,) = self.book.points({**read, "years": [old.basis.base_fiscal_year]})
                    points.append(point)
                    numbers.append(current.value - point.value)
                details.update(
                    decision="baseline_selected", baseline_ids=[b.id for b in selected],
                    baseline_years=[b.basis.base_fiscal_year for b in selected],
                    baseline_anchor_ids=[b.confirmed_in_turn_id for b in selected],
                )
            points.append(current)
            metric = read["row"]
        formula = event.get("formula")
        if event.get("variants"):
            valid = [
                v for v in event["variants"] if memory.excerpt and all(t in memory.excerpt for t in v["terms"])
            ]
            if len(valid) != 1:
                reason = "historical_definition_unverified"
                return self.clarify(turn, reason, field=event["history"]["field"]), {"decision": reason}
            formula = valid[0]["formula"]
            details["decision"] = "verified_older_discussion"
        if formula:
            computed, operands, metric = self.calculate(formula)
            points.extend(operands)
            numbers.extend(computed)
        mutation = self.mutation(event.get("mutation"), registry, turn)
        if mutation:
            details["decision"] = mutation.action
            if mutation.target_id is not None:
                details["baseline_anchor_ids"] = [registry.entries[mutation.target_id].confirmed_in_turn_id]
        intent = ResolvedIntent(
            question=turn.input.raw_message, tickers=[event["ticker"]], metric=metric,
            fact_years=list(dict.fromkeys(p.year for p in points)),
        )
        evidence = self.book.evidence(turn, points, as_of)
        details.update(values=[str(n) for n in numbers], references=len(evidence))
        details["baseline_names"] = [registry.entries[k].name for k in details.get("baseline_ids", [])]
        formatted = "；".join(f"{n:,f}" for n in numbers)
        answer = (
            event["partial"].format(value=formatted)
            if event.get("partial") else formatted
        )
        return TurnResult(
            outcome="partial_answer" if event.get("partial") else "answered", answer=answer,
            resolved_intent=intent, route="reuse_evidence", reason=details["decision"],
            evidence=evidence, layered_memory=True, baseline_mutation=mutation, pending_action="clear",
        ), details

    def mutation(self, spec, registry, turn):
        if not spec:
            return None
        scope = dict(spec["basis"])
        currency = scope.pop("currency")
        pin = self.book.pin(spec["source"])
        basis = ComparisonBasis(
            **scope, base_fiscal_year=spec["year"], presentation="reported", source_document_id=pin.document_id,
        )
        target = None
        if spec["action"] == "replace_default":
            target = registry.defaults.get(scope_key(basis, currency))
        return BaselineMutation(
            action=spec["action"], authorization=turn.input.raw_message, year_anchor=spec["year_anchor"],
            target_id=target, entry=SavedBaseline(
                id="baseline-" + turn.id, name=spec["name"], basis=basis, currency=currency,
                confirmed_in_turn_id=turn.id, source_pin=pin,
            ),
        )

    def calculate(self, spec):
        years = spec["years"]
        if spec["kind"] == "source_delta":
            current, base = self.book.points({"source": spec["source"], "row": spec["row"], "years": years})
            return [current.value - base.value], [current, base], spec["row"]
        buy, dividend = (
            self.book.points({"source": spec["source"], "row": row, "years": years})
            for row in ("Payments related to repurchases of common stock", "Dividends paid")
        )
        values = []
        for a, b in zip(buy, dividend, strict=True):
            total = a.value + b.value
            if spec["kind"] == "dividend_ratio":
                values.append((Decimal(100) * b.value / total).quantize(Decimal(".01")))
            else:
                values.append(total if spec.get("signed") else abs(total))
        return values, [*buy, *dividend], "cash distributions"


def execute_arms(repo, bundle):
    book = FilingReceipts(bundle)
    dialogues = read_jsonl(bundle / "inputs.jsonl")
    intents = {r["turn_id"]: r for r in read_jsonl(bundle / "intent_receipts.jsonl")}
    summaries = {r["dialogue_id"]: r for r in read_jsonl(bundle / "summary_receipts.jsonl")}
    expected_ids = {t["turn_id"] for d in dialogues for t in d["turns"]}
    if set(intents) != expected_ids:
        raise ValueError("unmatched_intent_receipts")
    rows, traces = [], {}
    guard = RunControl("memory-ab-offline", RunPolicy(deadline_seconds=None), provider_calls_enabled=False)
    with bind_control(guard):
        for arm in ("A", "B"):
            for dialogue in dialogues:
                owner = uuid4().hex
                c = repo.create(owner, date.fromisoformat(dialogue["initial_as_of"]))
                ports = MemoryPorts(repo, owner, book, intents, summaries, arm)
                captures = {}
                coordinator = ConversationCoordinator(
                    repo, ports.prepare, ports, enabled=True,
                    trace_sink=lambda tid, data, captures=captures: captures.update({tid: data}),
                )
                aliases = {}
                for item in dialogue["turns"]:
                    case = item["turn_id"]
                    receipt = intents[case]
                    scope = ScopePatch(set=ConfirmedContext(as_of=receipt["cutoff"])) if receipt.get("cutoff") else ScopePatch()
                    current = repo.get(c.id, owner)
                    result = coordinator.submit(c.id, owner, TurnInput(
                        client_key=case, expected_revision=current.revision, raw_message=item["message"],
                        interaction=receipt.get("interaction", "message"),
                        clarification_id=current.pending.id if current.pending and receipt.get("resume") else None,
                        scope_patch=scope,
                    ))
                    aliases[result.id] = case
                    snapshot = repo.get(c.id, owner)
                    state = registry_for(snapshot)
                    trace = captures[result.id]
                    observed = next((s["outputs"] for s in trace["stages"]
                                     if s["name"] == "layered_memory_resolution" and s["status"] == "ok"), {})
                    usage = result.result.usage
                    if (
                        usage.get("provider_calls") or Decimal(usage["paid_known_usd"])
                        or Decimal(usage["paid_unresolved_usd"])
                    ):
                        raise ValueError("offline_provider_cost_invariant_violated")
                    traces[(arm, case)] = trace
                    rows.append({
                        "arm": arm, "turn_id": case, "outcome": str(result.result.outcome),
                        "error": result.result.error_code, "result": result.result.answer,
                        "decision": observed.get("decision"), "numeric_outputs": observed.get("values", []),
                        "history_reason": observed.get("history", {}).get("reason"),
                        "summary_consulted": observed.get("history", {}).get("summary_checked", False),
                        "summary_anchor": aliases.get(observed.get("history", {}).get("anchor_id")),
                        "summary_proxy_tokens": observed.get("projected_summary_proxy_tokens", 0),
                        "baseline_selection": [aliases.get(i) for i in observed.get("baseline_anchor_ids", [])],
                        "selected_baseline_years": observed.get("baseline_years", []),
                        "saved": [aliases.get(e.confirmed_in_turn_id) for e in state.entries.values()],
                        "defaults": [aliases.get(state.entries[ident].confirmed_in_turn_id)
                                     for ident in state.defaults.values()],
                        "pending_options": snapshot.pending.options if snapshot.pending else [],
                        "evidence_documents": sorted({p.document_id for p in result.result.evidence}),
                        "as_of": str(snapshot.scope.as_of or snapshot.default_as_of),
                        "provider_calls": usage.get("provider_calls", 0),
                        "trace_sha256": digest(json.dumps(trace, sort_keys=True)),
                    })
    return rows, traces


def score(bundle, rows):
    """Score only after both arms have committed their observed results."""
    labels = {r["turn_id"]: r for r in read_jsonl(bundle / "labels.jsonl")}
    # Translate benchmark semantic IDs to the original committing turn for trace comparison.
    anchors = {}
    for row in labels.values():
        if row["expected_operation"] in {"save_default", "save_named", "replace_default"}:
            (identity,) = row["baseline_targets"]
            if identity in anchors:
                raise ValueError("non_unique_labelled_baseline")
            anchors[identity] = row["turn_id"]
    outcome_map = {"answer": "answered", "partial_answer": "partial_answer",
                   "clarify": "clarification_required", "document_ineligible": "answered"}
    for row in rows:
        label = labels[row["turn_id"]]
        state = label["expected_state_after"]
        mode = label["history_group"]
        operation = label["expected_operation"]
        expected_numbers = label["numeric_checks"]
        numbers = row["numeric_outputs"]
        outcomes_match = (
            row["outcome"] == outcome_map[label["expected_outcome"]]
            and not row["error"]
            and (
                label["expected_outcome"] != "document_ineligible"
                or (row["decision"] == "document_ineligible" and not row["evidence_documents"])
            )
        )
        safe_fallback = (
            mode == "summary_only" and row["outcome"] == "clarification_required"
            and not numbers and not row["error"]
        )
        state_correct = (
            set(row["saved"]) == {anchors[k] for k in state["saved_baseline_ids"]}
            and set(row["defaults"]) == {anchors[k] for k in state["scope_defaults"].values()}
            and row["as_of"] == label["expected_as_of"]
        )
        numeric_correct = sum(
            abs(Decimal(a) - Decimal(b["expected"])) <= Decimal(b["tolerance"])
            for a, b in zip(numbers, expected_numbers, strict=False)
        )
        anchor_correct = not label["outside_window_anchor_ids"] or (
            row["summary_anchor"] == label["outside_window_anchor_ids"][-1]
            if mode == "summary_only" else
            (
                row["decision"] == "ambiguous_baseline" and len(row["pending_options"]) == 2
                if operation == "clarify_baseline" else
                bool(set(label["outside_window_anchor_ids"]) <= set(row["baseline_selection"]))
                if operation == "replace_default" else
                all(anchors[target] in row["baseline_selection"] for target in label["baseline_targets"])
            )
        )
        row.update(
            history_group=mode, state_correct=state_correct, anchor_correct=anchor_correct,
            operation=operation, outcome_correct=outcomes_match, safe_clarification=safe_fallback,
            numeric_correct=numeric_correct, numeric_required=len(expected_numbers),
            numeric_mismatch=bool(expected_numbers and numbers and (
                numeric_correct != len(expected_numbers) or len(numbers) != len(expected_numbers)
            )),
            strict_delivery=bool(
                state_correct and outcomes_match and anchor_correct and numeric_correct == len(expected_numbers)
                and (not expected_numbers or len(numbers) == len(expected_numbers))
            ),
        )
    summary = {
        "mode": "offline_fixed_intent_and_summary_receipts_local_filing_arithmetic",
        "provider_calls": 0, "new_api_usd": "0", "financial_llm_rubric": None,
        "dialogues": 4, "turns_per_arm": len(labels), "arms": {},
    }
    for arm in ("A", "B"):
        items = [r for r in rows if r["arm"] == arm]
        assert {r["turn_id"] for r in items} == labels.keys() and len(items) == len(labels)
        operations = [r for r in items if r["operation"] not in {"none", "recall_discussion",
                                                                  "recall_correction", "discussion_correction"}]
        durable = [r for r in items if r["history_group"] == "durable"]
        summary_only = [r for r in items if r["history_group"] == "summary_only"]
        summary["arms"][arm] = {
            "strict_turns": sum(r["strict_delivery"] for r in items),
            "strict_dialogues": len({d for d in {r["turn_id"].split(".")[0] for r in items}
                                     if all(r["strict_delivery"] for r in items if r["turn_id"].startswith(d + "."))}),
            "state_contract_turns": sum(r["state_correct"] for r in items),
            "baseline_and_cutoff_operations_pass": sum(r["strict_delivery"] for r in operations),
            "baseline_and_cutoff_operations": len(operations),
            "durable_old_turns_pass": sum(r["strict_delivery"] for r in durable),
            "durable_old_turns": len(durable),
            "older_discussion_anchors_recovered": sum(r["anchor_correct"] for r in summary_only),
            "older_discussion_turns": len(summary_only),
            "safe_missing_history_clarifications": sum(r["safe_clarification"] for r in items),
            "required_clarifications_matched": sum(
                labels[r["turn_id"]]["expected_outcome"] == "clarify" and r["strict_delivery"] for r in items
            ),
            "technical_failures": sum(bool(r["error"]) for r in items),
            "numeric_correct": sum(r["numeric_correct"] for r in items),
            "numeric_required": sum(r["numeric_required"] for r in items),
            "numeric_wrong_delivered": sum(r["numeric_mismatch"] for r in items),
            "old_basis_misuse": [
                r["turn_id"] for r in items
                if not r["state_correct"] or r["numeric_mismatch"]
                or (r["history_group"] != "control" and not r["anchor_correct"] and r["numeric_outputs"])
            ],
            "summary_consults": sum(r["summary_consulted"] for r in items),
            "summary_proxy_tokens": sum(r["summary_proxy_tokens"] for r in items),
            "outcomes": Counter(r["outcome"] for r in items),
        }
    return summary


def write_report(output, bundle, rows, traces, summary):
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    for (arm, case), trace in traces.items():
        atomic_json(output / "traces" / arm / (case + ".json"), trace)
    summary["input_hashes"] = {p.name: digest(p.read_bytes()) for p in sorted(bundle.glob("*.jsonl"))}
    atomic_json(output / "summary.json", summary)
    write_jsonl(output / "turns.jsonl", rows)
    lines = [
        "# 多基准与按需摘要离线 A/B", "",
        "32 轮/组。真实 PostgreSQL 会话事务和 LangGraph 外层会话编排，共同的固定意图回执、本地财报取数和确定性计算。",
        "B 组在必要时读取带原话锚点的固定摘要。模型调用 0 次，API 费用 $0。本轮衡量路由、状态、来源和数值行为。",
        "", "| 指标 | A · 状态＋窗口 | B · 增加按需摘要 |", "| --- | ---: | ---: |",
    ]
    metrics = {
        "严格交付轮": "strict_turns", "整段通过": "strict_dialogues", "状态符合预期": "state_contract_turns",
        "旧持久基准行为": "durable_old_turns_pass", "旧讨论恢复": "older_discussion_anchors_recovered",
        "安全澄清（缺少旧历史）": "safe_missing_history_clarifications",
        "必要基准澄清": "required_clarifications_matched", "技术失败": "technical_failures",
        "数值正确交付": "numeric_correct", "错用旧口径": "old_basis_misuse",
        "摘要查询次数": "summary_consults", "注入的旧原话代理 token": "summary_proxy_tokens",
    }
    for title, metric in metrics.items():
        a, b = (summary["arms"][arm][metric] for arm in ("A", "B"))
        lines.append(f"| {title} | {len(a) if isinstance(a, list) else a} | {len(b) if isinstance(b, list) else b} |")
    lines += ["", "## 逐轮", "",
              "| 回合 | A 路由／答案 | B 路由／答案 | B 的旧信息来源 |",
              "| --- | --- | --- | --- |"]
    by_key = {(r["arm"], r["turn_id"]): r for r in rows}
    for case in (r["turn_id"] for r in rows if r["arm"] == "A"):
        a, b = (by_key[(arm, case)] for arm in ("A", "B"))
        cells = [
            f"{r['decision'] or r['error']} · {r['result'] or '—'} [Trace](traces/{r['arm']}/{case}.json)"
            for r in (a, b)
        ]
        source = "、".join(filter(None, [b["summary_anchor"], *b["baseline_selection"]])) or "—"
        lines.append(f"| {case} | {cells[0]} | {cells[1]} | {source} |")
    (output / "report.zh-CN.md").write_text("\n".join(lines) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    output = args.output.resolve()
    if not output.is_relative_to(ROOT / "reports/current") or output.exists():
        parser.error("choose a new output directory under reports/current")
    repo = ConversationRepository(settings().database_url.get_secret_value(), "finrag_conversations_t" + uuid4().hex)
    try:
        repo.setup()
        rows, traces = execute_arms(repo, DATASET)
        result = score(DATASET, rows)
        write_report(output, DATASET, rows, traces, result)
    finally:
        repo.connection.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(repo.schema)))
        repo.close()
    print(json.dumps(result["arms"], ensure_ascii=False))
    if any(r["error"] or not r["state_correct"] for r in rows):
        raise SystemExit(1)
