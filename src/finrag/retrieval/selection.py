"""One bounded pipeline for real queries and the optional HTTP API; no gold imports."""

import json

from finrag.agent.planner import PlanRejected
from finrag.core.config import ROOT
from finrag.retrieval.evidence import candidates_for_rerank, fetch_blocks, select_reranked
from finrag.retrieval.rerank import grade_candidates


def recoverable_candidate(shortlist, grades, events, *, minimum=1):
    """Prefer the top coarse hit whose only known issue is an invalid source range."""
    invalid = {
        issue.get("chunk_id")
        for batch in events
        for issue in batch.get("candidate_issues", [])
        if issue.get("reason") == "rerank_line_range_invalid" and issue.get("direct_evidence_signal")
        and issue.get("reported_score", 0) >= minimum
    }
    return next((h.chunk.id for h in shortlist if h.chunk.id in invalid and h.chunk.id not in grades), None)


def comparison_recovery(snapshot, plan, shortlist, grades, events, catalog, store):
    """Recover one current source, never the previous answer or a fabricated grade."""
    if snapshot is None or snapshot.as_of != plan.as_of or len(plan.companies) < 2:
        return None
    prior = {ref.chunk_id: ref for ref in snapshot.citations}
    invalid = {i["chunk_id"] for batch in events for i in batch.get("candidate_issues", [])
               if i.get("reason") == "rerank_direct_without_need_or_lines"}
    covered = {h.chunk.document_id for h in shortlist if grades.get(h.chunk.id, {}).get("s", 0) >= 3}
    for hit in shortlist:
        chunk = hit.chunk
        ref = prior.get(chunk.id)
        if (not ref or chunk.id not in invalid or chunk.id in grades or chunk.document_id in covered
                or ref.document_id != chunk.document_id):
            continue
        filing = catalog.by_id.get(ref.document_id)
        if (not filing or filing.sha256 != ref.document_hash or filing.filed_at > plan.as_of.isoformat()
                or filing.ticker in plan.excluded_tickers
                or not any(c.ticker == filing.ticker and filing.fiscal_year in c.report_years for c in plan.companies)):
            continue
        if not any(s["block_id"] == p.block_id and s["start"] < p.end and p.start < s["end"]
                   for s in chunk.spans for p in ref.spans):
            continue
        publication = store.publication(filing.id)
        if publication and publication["signature"] == ref.publication_id:
            return chunk.id
    return None


def select_context(data, plan, ranked, store, catalog, config, llm, ce, trace, *, comparison_sources=None):
    shortlist = ranked[: config.pipeline.context_candidate_limit]
    if len(shortlist) > 80 and config.reranker == "crossencoder":
        raise PlanRejected("crossencoder_limit80")
    blocks = fetch_blocks(shortlist, store)
    grades, priorities = {}, None
    ungraded = set()
    recovered = comparison = None
    with trace.stage(
        "rerank",
        {
            "method": config.reranker,
            "candidates": len(shortlist),
            "candidate_ids": [h.chunk.id for h in shortlist],
            "need_ids": [n.id for n in plan.needs],
        },
    ) as stage:
        if config.reranker == "llm":
            candidates = candidates_for_rerank(shortlist, blocks, catalog.by_id)
            logs = ROOT / "logs/serving_rerank" / data["query_id"]
            logs.mkdir(parents=True, exist_ok=True)
            grades, event = grade_candidates(
                data["inputs"],
                plan.model_dump(mode="json"),
                candidates,
                llm,
                ROOT / "data/cache/rerank",
                logs,
                budget_fallback=config.rerank_budget_fallback,
                compact_response=config.rerank_compact_response,
                compact_lines=config.rerank_compact_lines,
                **({"verified_partial_reuse": True} if config.rerank_verified_partial_reuse else {}),
            )
            ungraded = {
                chunk_id for batch in event for chunk_id in batch.get("ungraded_candidate_ids", [])
            }
            comparison = comparison_recovery(comparison_sources, plan, shortlist, grades, event, catalog, store)
            recovered = comparison or recoverable_candidate(shortlist, grades, event, minimum=config.rerank_min_context_grade)
        elif config.reranker == "crossencoder":
            query = json.dumps(
                {
                    "question": data["inputs"]["original_question"],
                    "reading_context": data["inputs"]["reading_context"],
                    "confirmed_context": data["inputs"]["confirmed_context"],
                    "as_of": data["inputs"]["as_of"],
                },
                ensure_ascii=False,
            )
            scores, event = ce.rank(query, [h.chunk.embedding_text for h in shortlist])
            priorities = {h.chunk.id: scores[i] for i, h in enumerate(shortlist)}
        else:
            priorities = {h.chunk.id: -i for i, h in enumerate(shortlist)}
            event = {"method": "coarse_order_only"}
        if priorities is not None:
            grades = {h.chunk.id: {"s": 1, "n": [], "l": []} for h in shortlist}
        stage["outputs"] = {
            "event": event,
            "scores": priorities if priorities is not None else grades,
            **({"ungraded_candidates": len(ungraded)} if ungraded else {}),
            **({"comparison_recovery_candidate" if comparison else "range_recovery_candidate": recovered}
               if recovered else {}),
        }
    shortlist = [h for h in shortlist if h.chunk.id in grades or h.chunk.id in ungraded or h.chunk.id == recovered]
    with trace.stage(
        "context_build",
        {
            "evidence_cap": config.evidence_tokens,
            "prompt_cap": config.full_prompt_tokens,
            "candidate_ids": [h.chunk.id for h in shortlist],
        },
    ) as stage:
        selected, texts, evidence, metadata = select_reranked(
            shortlist,
            grades,
            blocks,
            store,
            catalog.by_id,
            config.pipeline,
            data,
            config.evidence_tokens,
            config.full_prompt_tokens,
            priority_scores=priorities,
            max_items=config.max_context_items,
            min_grade=config.rerank_min_context_grade,
            ungraded_ids=ungraded,
            recovered_id=recovered,
            comparison_recovery=bool(comparison),
        )
        stage["outputs"] = {**metadata, "evidence": evidence}
    return selected, texts, evidence, metadata
