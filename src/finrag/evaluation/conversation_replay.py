"""Replay fixed financial dialogue prefixes, with local sources and no provider clients."""

import argparse
import json
import re
from collections import Counter
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from pathlib import Path

from finrag.agent.conversation import MemoryView, Resolution, RetrievalDecision
from finrag.agent.conversation_evidence import (
    GapJob,
    SourceBlock,
    merge_references,
    validate_gaps,
    validate_reference,
)
from finrag.agent.conversation_resolution import issuer_omission
from finrag.agent.planner import Catalog, ConfirmedContext
from finrag.agent.state import (
    ComparisonPatch,
    Conversation,
    EvidenceRef,
    apply_comparison_patch,
)
from finrag.core.config import ROOT
from finrag.core.files import atomic_json, digest, read_jsonl, write_jsonl
from finrag.core.models import Filing

DATASET = ROOT / "data/evaluation/conversation_financial_draft"
HISTORY_LIMIT = 2000
SUMMARY_LIMIT = 800
WINDOW = 2
CONTEXT_LIMIT = 8000
MODES = ("H0", "H1", "H2", "H0_masked", "H1_masked", "H2_masked")
REWRITE_SIGNAL = re.compile(
    r"^(那|它|他们|其中|剩下|这个|这些|指 |也|我刚说错|跟前|和上|顺带|回到|如果|"
    r"截止日|能看出|到底|用两|公司怎么|利润率|我主要|这份表|这项|合并总)"
    r"|刚才|同一个公式|同一个口径|前一年|加一行|并排"
)


def serialized_size(value):
    """Conservative token ceiling from UTF-8 bytes, independent of network/tokenizer cache."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def memory_view(history, summaries, *, mode, limit=HISTORY_LIMIT):
    arm = mode.split("_", maxsplit=1)[0]
    recent = list(history if arm == "H0" else history[-WINDOW:])
    fallback = None
    while serialized_size({"recent": recent}) > limit:
        if arm == "H0":
            return MemoryView(policy_id=mode, version="1", error_code="history_budget_exceeded"), {
                "recent_ids": [],
                "summary_ids": [],
                "fallback": None,
                "upper_bound": None,
            }
        recent.pop(0)
    recent_ids = [row["turn_id"] for row in recent]
    evicted = [row["turn_id"] for row in history if row["turn_id"] not in recent_ids]
    summary = {}
    if arm == "H2" and evicted:
        summary = {key: summaries[key] for key in evicted if key in summaries}
        if (
            serialized_size(summary) > SUMMARY_LIMIT
            or serialized_size({"recent": recent, "summary": summary}) > limit
        ):
            summary, fallback = {}, "summary_budget_exceeded"
    payload = {"recent": recent, **({"summary": summary} if summary else {})}
    view = MemoryView(
        policy_id=mode,
        version="1",
        text=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        source_turn_ids=[*recent_ids, *summary],
    )
    return view, {
        "recent_ids": recent_ids,
        "evicted_ids": evicted,
        "summary_ids": list(summary),
        "fallback": fallback,
        "upper_bound": serialized_size(payload),
    }


def scope_from_sources(sources):
    years = {}
    for source in sources:
        years.setdefault(source.ticker, set()).add(source.report_fy)
    return ConfirmedContext(
        companies=[
            {"ticker": ticker, "report_years": sorted(vals)} for ticker, vals in years.items()
        ]
        or None
    )


def unique_rows(rows, key):
    result = {row[key]: row for row in rows}
    if len(result) != len(rows):
        raise ValueError(f"duplicate_{key}")
    return result


def load_dataset(path):
    manifest = json.loads((path / "manifest.json").read_text())
    for name in ("inputs.jsonl", "labels.jsonl", "source_catalog.jsonl"):
        if digest((path / name).read_bytes()) != manifest["file_sha256"][name]:
            raise ValueError(f"dataset_hash_mismatch:{name}")
    inputs = unique_rows(read_jsonl(path / "inputs.jsonl"), "dialogue_id")
    labels = unique_rows(read_jsonl(path / "labels.jsonl"), "dialogue_id")
    if inputs.keys() != labels.keys():
        raise ValueError("input_label_dialogue_mismatch")
    seen = set()
    for key, dialogue in inputs.items():
        if set(dialogue) != {"dialogue_id", "as_of", "turns"}:
            raise ValueError("unexpected_runtime_dialogue_fields")
        records = labels[key]["turns"]
        prior = set()
        for message, label in zip(dialogue["turns"], records, strict=True):
            tid = message["turn_id"]
            if (
                set(message) != {"turn_id", "message"}
                or tid != label["turn_id"]
                or tid in seen
                or not re.fullmatch(r"[DS]\d+\.T\d+", tid)
                or not set(label["depends_on_turn_ids"]) <= prior
            ):
                raise ValueError("invalid_input_label_pair")
            prior.add(tid)
            seen.add(tid)
    receipts = json.loads((path / "replay_receipts.json").read_text())
    if receipts["rewrites"].keys() != seen or not receipts["summary_receipts"].keys() <= seen:
        raise ValueError("fixture_turn_coverage_mismatch")
    return manifest, inputs, labels, receipts


class LocalSourceReceipts:
    """Rehydrate pinned source spans. Publication identity is a local snapshot hash."""

    def __init__(self, root, catalog):
        self.filings = unique_rows(
            read_jsonl(root / "data/sources.jsonl")
            + read_jsonl(root / "data/generalization/sources.jsonl"),
            "id",
        )
        self.blocks, self.refs = {}, {}
        self.digests = {}
        for doc_id in {entry["document_id"] for entry in catalog}:
            filing = self.filings[doc_id]
            sha = digest((root / "data/raw" / f"{doc_id}.html").read_bytes())
            if sha != filing["sha256"]:
                raise ValueError(f"raw_hash_mismatch:{doc_id}")
            base = root / "data"
            if filing["ticker"] in {"GOOGL", "AMZN"}:
                base /= "generalization"
            path = base / "processed" / f"{doc_id}.blocks.jsonl"
            parsed = path.read_bytes()
            self.digests[doc_id] = {"raw_sha256": sha, "parsed_sha256": digest(parsed)}
            self.blocks[doc_id] = unique_rows([json.loads(s) for s in parsed.splitlines()], "id")
        self.sources = {}
        for item in catalog:
            doc = item["document_id"]
            filing = self.filings[doc]
            block = self.blocks[doc][item["block_id"]]
            for key, expected in (
                ("accession", filing["accession"]),
                ("filed_at", filing["filed_at"]),
                ("source_sha256", filing["sha256"]),
                ("report_fiscal_year", filing["fiscal_year"]),
                ("source_url", filing["source_url"]),
            ):
                if item[key] != expected:
                    raise ValueError(f"source_identity_mismatch:{item['id']}:{key}")
            source = SourceBlock(
                document_id=doc,
                accession=filing["accession"],
                document_hash=filing["sha256"],
                publication_id=digest(doc + self.digests[doc]["parsed_sha256"]),
                filed_at=filing["filed_at"],
                ticker=filing["ticker"],
                report_fy=filing["fiscal_year"],
                block_id=block["id"],
                text=block["text"],
            )
            start, end = (item[key] - block["start"] for key in ("start", "end"))
            if (
                not 0 <= start < end <= len(source.text)
                or digest(source.text[start:end]) != item["span_sha256"]
            ):
                raise ValueError(f"source_span_mismatch:{item['id']}")
            self.sources[item["id"]] = source
            self.refs[item["id"]] = EvidenceRef(
                id=item["id"],
                source_turn_id="unassigned",
                document_id=doc,
                accession=source.accession,
                document_hash=source.document_hash,
                publication_id=source.publication_id,
                filed_at=source.filed_at,
                block_id=source.block_id,
                report_fy=source.report_fy,
                start=start,
                end=end,
                quote_hash=item["span_sha256"],
            )

    def check(self, ref, scope, cutoff, *, relevant):
        return validate_reference(ref, self.sources[ref.id], scope, cutoff, relevant=relevant)

    def metadata_check(self, entries, cutoff):
        checks = []
        for entry in entries:
            filing = self.filings[entry["document_id"]]
            matches = all(entry[k] == filing[k] for k in ("accession", "filed_at", "source_url"))
            checks.append(
                {
                    "document_id": filing["id"],
                    "filed_at": filing["filed_at"],
                    "metadata_matches": matches,
                    "body_eligible": date.fromisoformat(filing["filed_at"]) <= cutoff,
                }
            )
        return checks

    def comparison_values(self, basis, probe, cutoff):
        """Read two fiscal date columns from the explicitly pinned table receipt."""
        source_id = probe["source_id"]
        ref = self.refs[source_id]
        if basis.metric != probe["metric"] or basis.presentation != probe["presentation"]:
            raise ValueError("comparison_metric_or_presentation_mismatch")
        scope = ConfirmedContext(ticker=basis.ticker, report_document_id=basis.source_document_id)
        inspection = self.check(ref, scope, cutoff, relevant=True)
        if not inspection["accepted"]:
            raise ValueError("comparison_source_" + inspection["reason"])
        table = inspection["text"]
        header, operating = table.split(probe["table_section"], 1)
        years = [
            int(y) for y in re.findall(r"\b(?:19|20)\d{2}\b", "\n".join(header.splitlines()[:3]))
        ]
        if (
            len(years) != len(set(years))
            or basis.unit != "USD million"
            or "(In millions)" not in header
        ):
            raise ValueError("unverified_comparison_columns_or_unit")
        rows = [
            line
            for line in operating.splitlines()
            if line.split("|", 1)[0].strip() == basis.business_scope
        ]
        if len(rows) != 1:
            raise ValueError("ambiguous_comparison_row")
        values = [
            Decimal(col.strip().replace(",", ""))
            for col in rows[0].split("|")
            if re.fullmatch(r"[\d,]+", col.strip())
        ]
        if len(values) != len(years):
            raise ValueError("comparison_values_missing")
        return values[years.index(probe["current_fiscal_year"])], values[
            years.index(basis.base_fiscal_year)
        ]


def norm(text):
    for old, new in {
        "英伟达": "NVDA",
        "美光": "MU",
        "谷歌云": "Google Cloud",
        "营业收入": "收入",
        "营收": "收入",
        "同比增速": "同比",
        "市场占有率": "市场份额",
        "别查季报": "排除季报",
    }.items():
        text = text.replace(old, new)
    text = re.sub(r"FY\s*(\d{2})(?!\d)", r"FY20\1", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", "", text).casefold()


def rewrite_replay(raw, receipt, history_ids, omission=None, *, bypass=False):
    results = {}
    for arm in ("Q0", "Q1", "Q2"):
        triggered = bool(REWRITE_SIGNAL.search(raw)) or bool(
            omission and omission.requires_resolution
        )
        use = not bypass and (arm == "Q1" or (arm == "Q2" and triggered))
        text = receipt["standalone_question"] if use else raw
        result = Resolution(
            policy_id=arm,
            version="1",
            resolved_question=text,
            source_turn_ids=receipt.get("source_turn_ids", []) if use else [],
            reason="fixed receipt" if use else "raw input",
        )
        missing = [term for term in receipt["required_markers"] if norm(term) not in norm(text)]
        forbidden = [
            term for term in receipt.get("forbidden_markers", []) if norm(term) in norm(text)
        ]
        reasons = []
        if missing:
            reasons.append("缺字段 " + "、".join(missing))
        if forbidden:
            reasons.append("含禁止改写 " + "、".join(forbidden))
        missing_anchors = (
            set(receipt.get("source_turn_ids", [])) - set(history_ids) if use else set()
        )
        if missing_anchors:
            reasons.append("回执所需历史不可见 " + "、".join(sorted(missing_anchors)))
        if arm == "Q2" and not use and missing:
            reasons.insert(0, "未触发改写")
        results[arm] = {
            "status": "bypass" if bypass else "pass" if not reasons else "fail",
            "rewritten": use,
            "question": result.resolved_question,
            "missing": missing,
            "forbidden": forbidden,
            "reasons": reasons,
            "history_ids_available": history_ids,
            "receipt_source_turn_ids": result.source_turn_ids,
            "issuer_omission": asdict(omission) if omission and arm == "Q2" else None,
            "trigger_reasons": (
                (["lexical_signal"] if REWRITE_SIGNAL.search(raw) else [])
                + ([omission.reason] if omission and omission.requires_resolution else [])
                if arm == "Q2" and use
                else []
            ),
            "search_queries": None,
        }
    return results


def retrieval_replay(tid, label, prior_refs, corpus, common_route=None):
    targets = set(label["source_ids"])
    cutoff = date.fromisoformat(label["expected_as_of"])
    # Evaluation-only oracle: reference IDs declare promised receipt coverage. No semantic
    # inference, candidate generation, or retrieval ranking is performed at this boundary.
    scope = scope_from_sources([corpus.sources[key] for key in sorted(targets)])
    old_checks = {
        key: corpus.check(ref, scope, cutoff, relevant=key in targets)
        for key, ref in sorted(prior_refs.items())
    }
    available = {key for key, check in old_checks.items() if check["accepted"]}
    metadata = corpus.metadata_check(label.get("filing_metadata_evidence", []), cutoff)
    results = {}
    for arm in ("R0", "R1", "R2"):
        reused = set()
        route = common_route
        if route == "transform":
            reused = available
        elif route is None:
            if arm == "R2" or (arm == "R1" and targets and targets <= available):
                reused = available
            route = (
                "retrieve_missing"
                if reused and targets - reused
                else "reuse_evidence"
                if reused
                else "retrieve_full"
            )
        new = targets - reused if route not in {"transform", "filing_metadata"} else set()
        decision = RetrievalDecision(
            policy_id=arm,
            version="1",
            route="transform" if route == "filing_metadata" else route,
            reason="reference-span fixed replay",
        )
        # One typed probe per report target. The real query planner may split a report
        # into multiple jobs or combine targets. These counts stay separate from SQL.
        grouped = {}
        for key in sorted(new):
            source = corpus.sources[key]
            grouped.setdefault((source.ticker, source.report_fy), []).append(key)
        jobs = validate_gaps(
            [
                GapJob(
                    need_id="probe-" + str(i),
                    description="; ".join(ids),
                    tickers=[ticker],
                    report_years=[year],
                )
                for i, ((ticker, year), ids) in enumerate(grouped.items(), 1)
            ],
            scope,
        )
        checks = {
            key: corpus.check(corpus.refs[key], scope, cutoff, relevant=True) for key in sorted(new)
        }
        merged, mapping = merge_references(
            [(prior_refs[k], old_checks[k]["text"], True) for k in sorted(reused)]
            + [
                (corpus.refs[k].model_copy(update={"source_turn_id": tid}), v["text"], False)
                for k, v in checks.items()
                if v["accepted"]
            ],
            max_characters=CONTEXT_LIMIT,  # Character length is checked again below in bytes.
        )
        retained = {item["previous_id"] for item in mapping.values()}
        context_bytes = sum(len(item["text"].encode()) for item in mapping.values())
        if context_bytes > CONTEXT_LIMIT:
            raise ValueError(f"replay_context_budget_exceeded:{tid}")
        missing = sorted(targets - retained)
        failures = [
            f"{key}: {checks[key]['reason']}"
            if key in checks and not checks[key]["accepted"]
            else f"{key}: required_span_not_delivered"
            for key in missing
        ]
        if route == "filing_metadata" and (
            not metadata or any(not e["metadata_matches"] or e["body_eligible"] for e in metadata)
        ):
            failures.append("metadata_boundary_mismatch")
        if retained & set(label.get("excluded_source_ids", [])):
            failures.append("excluded_source_delivered")
        results[arm] = {
            "route": route,
            "policy": decision.policy_id,
            "status": "fail" if failures else "pass",
            "reasons": failures,
            "reused": sorted(reused),
            "new_span_targets": sorted(new),
            "report_target_probes": [job.model_dump() for job in jobs],
            "delivered": sorted(retained),
            "rejected_old": {k: v["reason"] for k, v in old_checks.items() if not v["accepted"]},
            "citation_map": {
                k: {f: v[f] for f in ("source_turn_id", "previous_id", "document_id", "reused")}
                for k, v in mapping.items()
            },
            "metadata": metadata,
            "context_bytes": context_bytes,
            "old_source_ids_considered": sorted(prior_refs),
            "retained_count": len(merged),
        }
    return results


def scoped_catalog(root, corpus):
    registry = {}
    for name in ("companies.json", "generalization_companies.json"):
        for row in json.loads((root / "configs" / name).read_text()):
            registry[row["ticker"]] = row
    aliases = json.loads((root / "configs" / "serving_company_aliases.json").read_text())
    for ticker, extra in aliases.items():
        row = registry.setdefault(ticker, {"ticker": ticker, "name": ticker})
        row["aliases"] = sorted(set(row.get("aliases", [])) | set(extra))
    return Catalog([Filing(**row) for row in corpus.filings.values()], registry.values())


def stress_recovery(mode, view, detail, history, corpus, saved, probe, original, cutoff):
    anchor = probe["anchor"]
    prior = {row["turn_id"]: row for row in history}
    if anchor not in prior:
        raise ValueError("missing_comparison_probe_prefix")
    origins = []
    if not mode.endswith("_masked") and saved and saved.confirmed_in_turn_id == anchor:
        origins.append("persisted_confirmed_state")
    if anchor in detail["summary_ids"]:
        text = json.loads(view.text)["summary"][anchor]
        if (
            original.business_scope in text
            and original.metric in text
            and str(original.base_fiscal_year) in text
        ):
            origins.append("summary_receipt")
    if anchor in detail["recent_ids"]:
        text = prior[anchor]["assistant"]
        if (
            original.business_scope in text
            and original.metric in text
            and str(original.base_fiscal_year) in text
        ):
            origins.append("full_history" if mode.startswith("H0") else "rolling_window")
    if not origins:
        return {"origin": None, "anchor": anchor, "available_origins": []}
    basis = saved.basis if origins[0] == "persisted_confirmed_state" else original
    current, base = corpus.comparison_values(basis, probe, cutoff)
    return {
        "origin": origins[0],
        "anchor": anchor,
        "available_origins": origins,
        "confirmed_scope": basis.model_dump(mode="json"),
        "segment": basis.business_scope,
        "current_value": str(current),
        "base_value": str(base),
        "current_fiscal_year": probe["current_fiscal_year"],
        "base_fiscal_year": basis.base_fiscal_year,
        "delta_usd_million": str(current - base),
        "financial_source": probe["source_id"],
    }


def replay(path=DATASET, root=ROOT):
    manifest, inputs, labels, receipts = load_dataset(path)
    comparison_path = path / "comparison_replay_receipts.json"
    comparison_receipts = json.loads(comparison_path.read_text())
    patches = {
        key: ComparisonPatch.model_validate(value)
        for key, value in comparison_receipts["state_patches"].items()
    }
    probes = comparison_receipts["comparison_probes"]
    common_routes = comparison_receipts["common_routes"]
    corpus = LocalSourceReceipts(root, read_jsonl(path / "source_catalog.jsonl"))
    catalog = scoped_catalog(root, corpus)
    results = []
    for dialogue, group in inputs.items():
        history, prior_refs = [], {}
        conversation = Conversation(
            id=dialogue, owner_id="offline", created_at="offline", default_as_of=group["as_of"]
        )
        for request, label in zip(group["turns"], labels[dialogue]["turns"], strict=True):
            tid = request["turn_id"]
            probe = probes.get(tid)
            stored = conversation.comparison_baseline
            omission = issuer_omission(request["message"], history, catalog, conversation.scope)
            memories = {}
            for mode in MODES:
                view, detail = memory_view(history, receipts["summary_receipts"], mode=mode)
                missing = set(label["depends_on_turn_ids"]) - set(view.source_turn_ids)
                recovery = (
                    stress_recovery(
                        mode,
                        view,
                        detail,
                        history,
                        corpus,
                        stored,
                        probe,
                        patches[probe["anchor"]].set,
                        date.fromisoformat(label["expected_as_of"]),
                    )
                    if probe
                    else None
                )
                if recovery and recovery["origin"]:
                    missing.discard(probe["anchor"])
                failures = ([view.error_code] if view.error_code else []) + [
                    f"依赖回合不可见 {key}" for key in sorted(missing)
                ]
                memories[mode] = {
                    **detail,
                    "status": "fail" if failures else "pass",
                    "reasons": failures,
                    "recovery": recovery,
                    "dependency_ids": label["depends_on_turn_ids"],
                }
            rewrite_history = set(memories["H1"]["recent_ids"])
            if stored:
                rewrite_history.add(stored.confirmed_in_turn_id)
            if omission.source_turn_id:
                rewrite_history.add(omission.source_turn_id)
            result = {
                "turn_id": tid,
                "dialogue_id": dialogue,
                "question": request["message"],
                "expected_outcome": label["expected_outcome"],
                "cutoff": label["expected_as_of"],
                "memory": memories,
                "rewrite": rewrite_replay(
                    request["message"],
                    receipts["rewrites"][tid],
                    sorted(rewrite_history),
                    omission,
                    bypass=common_routes.get(tid) == "transform",
                ),
                "retrieval": retrieval_replay(
                    tid, label, prior_refs, corpus, common_routes.get(tid)
                ),
                "comparison_state_before": stored.model_dump(mode="json") if stored else None,
                "comparison_read_revision": conversation.revision,
            }
            # Record the explicit prior state change once. Future turns read a fresh copy of
            # the serialized conversation, like the PostgreSQL JSONB adapter.
            conversation.comparison_baseline = apply_comparison_patch(stored, patches.get(tid), tid)
            conversation.revision += 1
            conversation = Conversation.model_validate_json(conversation.model_dump_json())
            result["comparison_state_after"] = (
                conversation.comparison_baseline.model_dump(mode="json")
                if conversation.comparison_baseline
                else None
            )
            results.append(result)
            history.append(
                {
                    "turn_id": tid,
                    "user": request["message"],
                    "assistant": label["acceptable_behavior"],
                }
            )
            for key in label["source_ids"]:
                prior_refs.setdefault(
                    key, corpus.refs[key].model_copy(update={"source_turn_id": tid})
                )
    return (
        results,
        {
            "dataset_version": manifest["version"],
            "input_hashes": manifest["file_sha256"],
            "receipts_sha256": digest((path / "replay_receipts.json").read_bytes()),
            "comparison_receipts_sha256": digest(comparison_path.read_bytes()),
            "runner_sha256": digest(Path(__file__).read_bytes()),
            "local_sources": corpus.digests,
            "issuer_catalog_sha256": digest(
                json.dumps(catalog.companies, sort_keys=True, ensure_ascii=False)
            ),
            "provider_calls": 0,
            "actual_api_usd": "0",
            "token_measurement": "utf8_bytes_conservative_bound",
            "history_upper_bound": HISTORY_LIMIT,
            "summary_upper_bound": SUMMARY_LIMIT,
            "context_upper_bound": CONTEXT_LIMIT,
        },
        corpus,
    )


def fault_probes(corpus):
    ref = corpus.refs["AMD25.721"]
    scope = scope_from_sources([corpus.sources[ref.id]])
    cutoff = date(2026, 11, 18)
    cases = {
        "wrong_publication": corpus.check(
            ref.model_copy(update={"publication_id": "changed"}), scope, cutoff, relevant=True
        ),
        "wrong_quote": corpus.check(
            ref.model_copy(update={"quote_hash": "f" * 64}), scope, cutoff, relevant=True
        ),
        "irrelevant": corpus.check(ref, scope, cutoff, relevant=False),
        "wrong_company": corpus.check(ref, ConfirmedContext(ticker="NVDA"), cutoff, relevant=True),
        "after_cutoff": corpus.check(
            corpus.refs["NVDA24.501"],
            ConfirmedContext(ticker="NVDA"),
            date(2024, 2, 20),
            relevant=True,
        ),
    }
    expected = [
        "publication_id_mismatch",
        "quote_hash_mismatch",
        "relevance_not_confirmed",
        "company_out_of_scope",
        "after_cutoff",
    ]
    summary, detail = memory_view(
        [{"turn_id": str(i), "user": "u", "assistant": "a"} for i in range(4)],
        {"0": "x" * 1000},
        mode="H2",
    )
    rewrite = rewrite_replay(
        "英伟达也加一行",
        {
            "standalone_question": "NVDA 改用合并支出",
            "required_markers": ["AMD", "固定资产"],
            "forbidden_markers": ["改用合并支出"],
        },
        [],
    )["Q1"]
    results = {
        key: {"observed": v["reason"], "passed": not v["accepted"] and v["reason"] == want}
        for (key, v), want in zip(cases.items(), expected, strict=True)
    }
    results["oversized_summary_fallback"] = {
        "observed": detail["fallback"],
        "passed": detail["fallback"] == "summary_budget_exceeded"
        and summary.source_turn_ids == ["2", "3"],
    }
    results["rewrite_scope_drift"] = {
        "observed": rewrite["reasons"],
        "passed": rewrite["status"] == "fail"
        and len(rewrite["missing"]) == 2
        and bool(rewrite["forbidden"]),
    }
    return results


def summarize(rows, faults):
    sections = {}
    for layer in ("memory", "rewrite", "retrieval"):
        sections[layer] = {}
        for arm in rows[0][layer]:
            records = [r[layer][arm] for r in rows]
            entry = dict(Counter(r["status"] for r in records))
            entry["planned"] = len(records)
            if layer == "rewrite":
                entry["rewritten"] = sum(r["rewritten"] for r in records)
            if layer == "retrieval":
                entry["new_reference_targets"] = sum(len(r["new_span_targets"]) for r in records)
                entry["report_target_probes"] = sum(len(r["report_target_probes"]) for r in records)
                entry["routes"] = dict(Counter(r["route"] for r in records))
            sections[layer][arm] = entry
    return {
        "turns": len(rows),
        "dialogues": len({r["dialogue_id"] for r in rows}),
        "arms": sections,
        "S01_T13": next(r["memory"] for r in rows if r["memory"]["H1"]["recovery"] is not None),
        "fault_probes": faults,
    }


def report(rows, summary):
    def value(record):
        if record["status"] == "fail":
            return "失败：" + "；".join(record["reasons"])
        return "跳过" if record["status"] == "bypass" else "通过"

    lines = [
        "# 49 轮固定前缀回放",
        "",
        (
            "本次为离线组件对照。历史助手消息、独立改写与语义支持集合来自固定回执。"
            "所有财报 span 来自本地校验快照。实际模型、检索和生成次数均为 0。"
        ),
        "",
        "| 层 | 实验臂 | 通过 | 失败 | 共同跳过 | 改写回执次数／新增参考片段目标 |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for layer, arms in summary["arms"].items():
        for arm, row in arms.items():
            lines.append(
                f"| {layer} | {arm} | {row.get('pass', 0)} | {row.get('fail', 0)} | "
                f"{row.get('bypass', 0)} | {row.get('rewritten', row.get('new_reference_targets', '—'))} |"
            )
    lines += [
        "",
        "## S01.T13 的信息来源",
        "",
        (
            "屏蔽组移除两臂共用的 T02 确认状态，同时保留原前缀顺序和财报源。"
            "运行报告将已确认状态、近期原文和摘要视为不同证据渠道。"
        ),
        "",
        "| 实验臂 | 原始历史窗口 | 摘要锚点 | 措辞口径与基准来自 | 财报差额（百万美元） |",
        "| --- | --- | --- | --- | ---: |",
    ]
    for arm, r in summary["S01_T13"].items():
        found = r["recovery"]
        lines.append(
            f"| {arm} | {', '.join(r['recent_ids'])} | {', '.join(r['summary_ids']) or '—'} | "
            f"{found['origin'] or '未恢复 T02'} | {found.get('delta_usd_million', '—')} |"
        )
    lines += [
        "",
        (
            "金额由 AMD25.721 的 Operating income (loss) 部分按年列重读。"
            "Client and Gaming 合并分部 FY2025 为 2,855，FY2024 重述为 1,187。"
            "T12 的 3,694 属全公司合并利润。"
        ),
        "",
        "## 逐轮结果",
        "",
        (
            "H 列给出依赖回合是否可见。Q 列检查独立问题的人工字段契约，"
            "Q0 的原话缺字段不表示现有 planner 会失败。R 列为新参考片段目标数，单位是 span。"
            "实际 SQL、embedding、精排、回答正确率和美元节省本轮均无测量值。"
        ),
        "",
        "| 回合 | H1 / H2（有状态） | H1 / H2（屏蔽） | Q0 | Q1 | Q2 | R0 / R1 / R2 新片段 | R 问题 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        h, q, r = (row[k] for k in ("memory", "rewrite", "retrieval"))
        new = " / ".join(str(len(r[a]["new_span_targets"])) for a in ("R0", "R1", "R2"))
        reasons = [f"{a} {msg}" for a, v in r.items() for msg in v["reasons"]]
        lines.append(
            f"| {row['turn_id']} | {value(h['H1'])} / {value(h['H2'])} | "
            f"{value(h['H1_masked'])} / {value(h['H2_masked'])} | "
            f"{value(q['Q0'])} | {value(q['Q1'])} | {value(q['Q2'])} | {new} | "
            f"{'；'.join(reasons) or '—'} |"
        )
    lines += [
        "",
        "## 需要复核的 Q2 回合",
        "",
        (
            "剩余差异涉及首轮销售口语、中文日期、财年写法、可用报告目录及相对财年。"
            "独立问题字段探针需要区分表述形式和真实范围丢失。"
        ),
        "",
    ]
    lines += [
        f"- {row['turn_id']}「{row['question']}」{value(row['rewrite']['Q2'])}。"
        for row in rows
        if row["rewrite"]["Q2"]["status"] == "fail"
    ]
    lines += ["", "## 证据复用例子", ""]
    for tid in ("D03.T02", "D05.T03", "D06.T02", "D07.T02", "D07.T03", "D09.T02"):
        row = next(r for r in rows if r["turn_id"] == tid)
        result = row["retrieval"]["R2"]
        rejected = ", ".join(f"{key}={code}" for key, code in result["rejected_old"].items())
        lines.append(
            f"- {tid} · {result['route']}。复用 {', '.join(result['reused']) or '无'}。"
            f"新增 {', '.join(result['new_span_targets']) or '无'}。"
            f"拒绝旧引用 {rejected or '无'}。"
        )
    lines += ["", "## 故障注入", ""] + [
        f"- {key}：{'通过' if v['passed'] else '失败'}。观察 {v['observed']}"
        for key, v in summary["fault_probes"].items()
    ]
    lines += [
        "",
        (
            "逐轮结构化结果见 turns.jsonl（含旧引用逐条拒绝原因、已复用来源、引用映射和改写文本）。"
            "summary.json 给出分母及 S01 的恢复细节。manifest.json 记录输入、回执与本地来源身份。"
        ),
    ]
    return "\n".join(lines) + "\n"


def before_after(baseline_dir, rows, identity):
    """Pair the same user turns and receipts without silently changing the denominators."""
    before_manifest = json.loads((baseline_dir / "manifest.json").read_text())
    for key in (
        "dataset_version",
        "input_hashes",
        "receipts_sha256",
        "local_sources",
        "token_measurement",
        "history_upper_bound",
        "summary_upper_bound",
        "context_upper_bound",
    ):
        if before_manifest[key] != identity[key]:
            raise ValueError(f"unmatched_replay_identity:{key}")
    baseline = read_jsonl(baseline_dir / "turns.jsonl")
    if [row["turn_id"] for row in baseline] != [row["turn_id"] for row in rows]:
        raise ValueError("unmatched_replay_turns")
    paired = []
    for old, new in zip(baseline, rows, strict=True):
        q0, q1 = old["rewrite"]["Q2"], new["rewrite"]["Q2"]
        h0, h1 = old["memory"]["H1"]["recovery"], new["memory"]["H1"]["recovery"]
        paired.append(
            {
                "turn_id": new["turn_id"],
                "question": new["question"],
                "before": {"Q2": q0, "H1_recovery": h0},
                "after": {
                    "Q2": q1,
                    "H1_recovery": h1,
                    "state_before": new["comparison_state_before"],
                    "state_after": new["comparison_state_after"],
                    "read_revision": new["comparison_read_revision"],
                },
                "retrieval_unchanged": old["retrieval"] == new["retrieval"],
            }
        )
    return paired, before_manifest["runner_sha256"]


def comparison_report(pairs):
    def count(side, key):
        q2 = [row[side]["Q2"] for row in pairs]
        if key == "rewrite":
            return sum(row["rewritten"] for row in q2)
        return sum(row["status"] == key for row in q2)

    lines = [
        "# 多轮状态与按需改写 · 前后对照",
        "",
        (
            "49 轮使用相同的用户输入、评分标签、历史助手回执、改写回执与财报快照。"
            "新版新增独立的类型化确认回执，用于测试状态写入及恢复。API 调用 0 次。"
        ),
        "",
        "| 指标 | 优化前 | 优化后 |",
        "| --- | ---: | ---: |",
        f"| Q2 字段契约通过（48 轮适用） | {count('before', 'pass')} | {count('after', 'pass')} |",
        f"| Q2 使用改写回执次数 | {count('before', 'rewrite')} | {count('after', 'rewrite')} |",
        f"| Q2 字段契约失败 | {count('before', 'fail')} | {count('after', 'fail')} |",
        "",
        f"证据路线及新旧片段逐轮完全一致：{sum(p['retrieval_unchanged'] for p in pairs)}/{len(pairs)}。",
        "",
        "## 有变化的回合",
        "",
    ]
    for row in pairs:
        old, new = (row[k]["Q2"] for k in ("before", "after"))
        restored = row["after"]["H1_recovery"]
        if restored:
            lines += [
                (
                    f"- **{row['turn_id']}**：H1 来源从 {row['before']['H1_recovery']['origin']} "
                    f"变为 {restored['origin']}。回合开始的 revision 为 {row['after']['read_revision']}，"
                    f"确认回合为 {restored['anchor']}。"
                    f"按 {restored['financial_source']} 重读 {restored['current_value']} − "
                    f"{restored['base_value']} = {restored['delta_usd_million']} 百万美元。"
                    "最近两轮窗口或其中的公司整体利润未改写旧的分部口径。"
                ),
            ]
        elif (old["status"], old["rewritten"]) != (new["status"], new["rewritten"]):
            omission = new["issuer_omission"]
            lines.append(
                f"- **{row['turn_id']}**「{row['question']}」：{old['status']} → {new['status']}。"
                f"此前 {'、'.join(old['reasons'])}。目录识别的候选 "
                f"{'、'.join(omission['candidates'])} 来自 {omission['source_turn_id']}。"
                f"固定改写为「{new['question']}」。"
            )
    lines += ["", "## 剩余字段缺口", ""]
    for row in pairs:
        q2 = row["after"]["Q2"]
        if q2["status"] == "fail":
            lines.append(f"- {row['turn_id']} · {'；'.join(q2['reasons'])}。")
    lines += [
        "",
        "## 49 轮配对明细",
        "",
        "| 回合 | Q2 前 | Q2 后 | 确认状态来源（本轮开始 → 结束） | 证据路线一致 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in pairs:
        old, new = (row[k]["Q2"] for k in ("before", "after"))
        a, b = (
            (row["after"][key] or {}).get("confirmed_in_turn_id", "—")
            for key in ("state_before", "state_after")
        )
        lines.append(
            f"| {row['turn_id']} | {old['status']} | {new['status']} | {a} → {b} | "
            f"{'是' if row['retrieval_unchanged'] else '否'} |"
        )
    lines += [
        "",
        (
            "逐轮引用与恢复检查见 report.zh-CN.md，完整配对原始记录见 comparison.jsonl。"
            "口语转类型化确认及模型改写质量需要后续验证。"
        ),
    ]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--before-run", type=Path, help="Prior fixed-prefix report to pair")
    args = parser.parse_args(argv)
    if not args.output.resolve().is_relative_to(ROOT / "reports/current") or args.output.exists():
        parser.error("choose a new directory under reports/current")
    rows, identity, corpus = replay(args.dataset)
    faults = fault_probes(corpus)
    summary = summarize(rows, faults)
    pairs = None
    if args.before_run:
        pairs, before_hash = before_after(args.before_run, rows, identity)
        identity["before_runner_sha256"] = before_hash
    args.output.mkdir(parents=True)
    atomic_json(args.output / "manifest.json", identity)
    atomic_json(args.output / "summary.json", summary)
    write_jsonl(args.output / "turns.jsonl", rows)
    if pairs is not None:
        write_jsonl(args.output / "comparison.jsonl", pairs)
        atomic_json(args.output / "comparison.zh-CN.md", comparison_report(pairs), raw=True)
    atomic_json(args.output / "report.zh-CN.md", report(rows, summary), raw=True)
    print(
        json.dumps(
            {
                "turns": summary["turns"],
                "arms": summary["arms"],
                "fault_probes_passed": sum(v["passed"] for v in faults.values()),
            },
            ensure_ascii=False,
        )
    )
    if not all(v["passed"] for v in faults.values()):
        raise SystemExit(1)
