"""Run both memory policies through the native conversation service under one ledger cap."""

import json
from collections import Counter
from datetime import date
from decimal import Decimal
from uuid import uuid4

from psycopg import sql

from finrag.core.config import ROOT, settings
from finrag.core.files import atomic_json, digest, read_jsonl, write_jsonl
from finrag.evaluation.answers import require
from finrag.evaluation.conversation_live import publication_snapshot
from finrag.providers.llm import Budget, budget_scope
from finrag.serving.conversation_api import live_factory
from finrag.serving.conversations import ConversationRepository
from finrag.serving.resources import load_config, resources, shared_budget

ARMS = ("window", "summary")
PRIVATE_RUNS = ROOT / "logs/conversation-memory-acceptance"
EVALUATION_PROFILE = ROOT / "configs/conversation-memory-evaluation.json"


def verified_publications(snapshot, sources):
    indexed = {row["document_id"]: row for row in snapshot["indexed_documents"]}
    checked = set()
    for reference in sources:
        doc_id = reference["document_id"]
        filing = snapshot["documents"].get(doc_id)
        publication = indexed.get(doc_id)
        require(bool(
            filing and publication and publication["chunks"] > 0 and publication["signature"]
            and all(filing[k] == reference[k] for k in (
                "sha256", "accession", "ticker", "fiscal_year", "filed_at", "period_end", "source_url",
            ))
        ), f"required filing is absent, unindexed, or differs from the reference: {doc_id}")
        checked.add(doc_id)
    return checked


def current_publication(config):
    with resources(config, models=False) as (store, _, _, _), store.connection.transaction():
        store.connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        snapshot = publication_snapshot(store)
        catalog = store.catalog()
        cutoffs = sorted({date.fromisoformat(report.filed_at) for report in catalog.filings})
        snapshot["business_references_by_cutoff"] = {
            cutoff.isoformat(): {
                row["ticker"]: row["business_references"]
                for row in catalog.metadata(cutoff) if row.get("business_references")
            }
            for cutoff in cutoffs
        }
        return snapshot


def environment_preflight(dataset, config_path):
    manifest = json.loads((dataset / "manifest.json").read_text())
    source_path = dataset / "source_catalog.jsonl"
    require(digest(source_path.read_bytes()) == manifest["files"][source_path.name], "source catalog hash mismatch")
    profile = config_path or EVALUATION_PROFILE
    cfg = load_config(profile)
    snapshot = current_publication(cfg)
    sources = read_jsonl(source_path)
    checked = verified_publications(snapshot, sources)
    return {
        "profile_sha256": digest(profile.read_bytes()),
        "dataset_status": manifest["status"],
        "publication_sha256": digest(json.dumps(snapshot, sort_keys=True)),
        "index_id": snapshot["index_id"], "vector_search": cfg.vector_search,
        "published_documents": len(snapshot["indexed_documents"]),
        "published_chunks": sum(row["chunks"] for row in snapshot["indexed_documents"]),
        "business_reference_cutoffs": len(snapshot["business_references_by_cutoff"]),
        "required_documents_verified": len(checked), "provider_clients_created": 0,
    }


def continuation_schedule(origin, dialogues):
    raw_manifest = (origin / "manifest.json").read_bytes()
    previous = json.loads(raw_manifest)
    require(
        previous["execution"] == "live_provider" and previous["status"] == "stopped"
        and previous["stop"] == "uncertain_debit" and not previous.get("continuation"),
        "only an original live run stopped on uncertain billing can be continued",
    )
    require(
        previous["scope"] == "conversation-memory-acceptance-" + digest(str(origin)),
        "original batch identity does not match its directory",
    )
    started = {entry["dialogue"] for entry in previous["order"]}
    require(started and started < {item["dialogue_id"] for item in dialogues},
            "no untouched dialogues to continue")
    known_turns = {
        turn["turn_id"] for dialogue in dialogues if dialogue["dialogue_id"] in started
        for turn in dialogue["turns"]
    }
    for arm in ARMS:
        path = origin / f"{arm}-observations.jsonl"
        artifact = previous["artifacts"][arm]
        require(digest(path.read_bytes()) == artifact["observations_sha256"],
                f"original {arm} observations changed")
        rows = read_jsonl(path)
        require(len(rows) == artifact["captured"] and all(r["turn_id"] in known_turns for r in rows),
                f"original {arm} observations do not match the schedule")
    return previous, {
        "origin_manifest_sha256": digest(raw_manifest), "excluded_dialogues": sorted(started),
    }


def run_pair(dialogues, factories, budget, cap, output, publication, setup, *, fixture=False, previous=None):
    from finrag.evaluation.conversation_memory_acceptance import (
        capture_observations,
        observe_schedule,
    )

    require(set(factories) == set(ARMS), "both memory arms are required")
    require(cap.is_finite() and cap > 0, "invalid batch cap")
    output.mkdir(mode=0o700, parents=True)
    scope = previous["scope"] if previous else "conversation-memory-acceptance-" + digest(str(output.resolve()))
    snapshots = {arm: [] for arm in ARMS}
    committed = {arm: [] for arm in ARMS}
    run = {
        **setup, "execution": "offline_fixture" if fixture else "live_provider",
        "status": "in_progress", "order": [], "scope": scope, "batch_cap_usd": str(cap),
        "cache_policy": "shared caches; first arm alternates by dialogue",
    }
    stop = None
    with budget_scope(scope, cap):
        try:
            budget.check_halt()
            before = budget.snapshot()
            remaining = (
                Decimal(before["stop_usd"]) - Decimal(before["known_peak_list_cost_usd"])
                - Decimal(before["unresolved_reserved_usd"])
            )
            already_used = sum(
                Decimal(before["batch"][name]) for name in ("known_usd", "unresolved_usd")
            )
            require(0 < cap - already_used < remaining, "batch exceeds available project ledger balance")
            if previous:
                require(
                    before["batch"] == previous["budget_after"]["batch"],
                    "original batch ledger changed; review before continuing",
                )
            else:
                require(already_used == 0, "batch scope already used")
            run["budget_before"] = before
            run["publication"] = publication()
            atomic_json(output / "manifest.json", run)
            for n, dialogue in enumerate(dialogues):
                if dialogue["dialogue_id"] in setup.get("continuation", {}).get("excluded_dialogues", ()):
                    continue
                for arm in ARMS if n % 2 == 0 else reversed(ARMS):
                    if publication() != run["publication"]:
                        stop = "publication_changed"
                        break
                    run["order"].append({"dialogue": dialogue["dialogue_id"], "arm": arm})
                    for snapshot in observe_schedule(factories[arm], [dialogue]):
                        snapshots[arm].append(snapshot)
                        write_jsonl(output / f"{arm}-snapshots.jsonl", snapshots[arm])
                        result = snapshot["turn"]["result"]
                        if not result or snapshot["trace"].get("status") == "not_recorded":
                            stop = "turn_or_trace_unavailable"
                            break
                        committed[arm].append(snapshot)
                        if result["billing_unknown"]:
                            stop = "uncertain_debit"
                        elif result.get("outcome") == "budget_exhausted":
                            stop = "budget_stop"
                        elif budget.snapshot()["halted"]:
                            stop = "ledger_halted"
                        if stop:
                            break
                    if stop:
                        break
                if stop:
                    break
            if publication() != run["publication"]:
                stop = "publication_changed"
        except BaseException as exc:
            stop = stop or type(exc).__name__
            raise
        finally:
            run["status"] = "stopped" if stop else "partial" if previous else "completed"
            run["stop"] = stop
            run["budget_after"] = budget.snapshot()
            run["artifacts"] = {}
            for arm, rows in committed.items():
                artifact = output / f"{arm}-observations.jsonl"
                write_jsonl(artifact, capture_observations(dialogues, rows))
                attempts = Counter()
                caches = Counter()
                for row in rows:
                    attempts.update((row["turn"]["result"] or {}).get(
                        "usage", {}
                    ).get("provider_attempts_by_purpose", {}))
                    for stage in row["trace"].get("stages", []):
                        stage_output = stage.get("outputs") or {}
                        if stage["name"] == "query_plan" and stage_output.get("cached"):
                            caches["query_plan"] += 1
                        if stage["name"] == "rerank" and isinstance(stage_output.get("event"), list):
                            caches["rerank_batches"] += sum(
                                bool(event.get("cached")) for event in stage_output["event"]
                            )
                run["artifacts"][arm] = {
                    "captured": len(rows), "observations_sha256": digest(artifact.read_bytes()),
                    "provider_attempts_by_purpose": dict(attempts), "cache_hits": dict(caches),
                }
            atomic_json(output / "manifest.json", run)
    return run


def run_approved(dataset, output, config_path, cap, shared_stop, authorization, *, continue_from=None):
    from finrag.evaluation.conversation_memory_acceptance import RUBRIC, runtime_inputs

    manifest = json.loads((dataset / "manifest.json").read_text())
    require(manifest["status"] == "reviewed_acceptance", "independent reference review is required")
    for name in ("inputs.jsonl", "labels.jsonl", "source_catalog.jsonl"):
        require(
            digest((dataset / name).read_bytes()) == manifest["files"][name],
            f"reviewed dataset file changed: {name}",
        )
    output = output.resolve()
    require(output.is_relative_to(PRIVATE_RUNS) and output != PRIVATE_RUNS, "use a new private run directory")
    dialogues = runtime_inputs(dataset)
    profile = config_path or EVALUATION_PROFILE
    cfg = load_config(profile)
    initial_publication = current_publication(cfg)
    verified_publications(initial_publication, read_jsonl(dataset / "source_catalog.jsonl"))
    ledger = shared_budget(cfg)
    budget = Budget(ledger.path, shared_stop, authorization_usd=authorization)
    dsn = settings().database_url.get_secret_value()
    setup = {
        "dataset_files": manifest["files"], "rubric_sha256": digest(RUBRIC.read_bytes()),
        "profile_sha256": digest(profile.read_bytes()),
        "config": cfg.model_dump(mode="json"),
        "code_sha256": {
            str(path.relative_to(ROOT)): digest(path.read_bytes())
            for path in sorted((ROOT / "src/finrag").rglob("*.py"))
        },
    }
    previous = None
    if continue_from:
        origin = continue_from.resolve()
        require(origin.is_relative_to(PRIVATE_RUNS) and origin != PRIVATE_RUNS,
                "original run must be inside the private run directory")
        require(output == origin.with_name(origin.name + "-continuation"),
                "use the original run name with a -continuation suffix")
        previous, setup["continuation"] = continuation_schedule(origin, dialogues)
        require(
            cap == Decimal(previous["batch_cap_usd"])
            and shared_stop == Decimal(previous["budget_after"]["stop_usd"])
            and authorization == Decimal(previous["budget_after"]["authorization_usd"]),
            "continuation must keep the original limits",
        )
        require(all(setup[key] == previous[key] for key in (
            "dataset_files", "rubric_sha256", "profile_sha256", "config",
        )) and initial_publication == previous["publication"], "original run inputs changed")
        orchestration = {
            "src/finrag/evaluation/conversation_memory_run.py",
            "src/finrag/evaluation/conversation_memory_acceptance.py",
        }
        require(
            {k: v for k, v in setup["code_sha256"].items() if k not in orchestration}
            == {k: v for k, v in previous["code_sha256"].items() if k not in orchestration},
            "original runtime code changed",
        )

    def publication():
        snapshot = current_publication(cfg)
        require(snapshot == initial_publication, "acceptance filing publication changed")
        return snapshot

    repo = ConversationRepository(dsn, "finrag_conversations_t" + uuid4().hex)
    try:
        repo.setup()
        factories = {
            arm: live_factory(
                dsn, output / f"{arm}-traces", cfg, repo.schema,
                memory_policy=arm, operation_budget=budget,
            )
            for arm in ARMS
        }
        if previous:
            return run_pair(dialogues, factories, budget, cap, output, publication, setup, previous=previous)
        return run_pair(dialogues, factories, budget, cap, output, publication, setup)
    finally:
        repo.connection.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(repo.schema)))
        repo.close()
