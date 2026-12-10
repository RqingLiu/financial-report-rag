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


def select_context(data, plan, ranked, store, catalog, config, llm, ce, trace):
    shortlist = ranked[: config.pipeline.context_candidate_limit]
    if len(shortlist) > 80 and config.reranker == "crossencoder":
        raise PlanRejected("crossencoder_limit80")
    blocks = fetch_blocks(shortlist, store)
    grades, priorities = {}, None
    ungraded = set()
    recovered = None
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
            recovered = recoverable_candidate(shortlist, grades, event, minimum=config.rerank_min_context_grade)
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
            **({"range_recovery_candidate": recovered} if recovered else {}),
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
        )
        stage["outputs"] = {**metadata, "evidence": evidence}
    return selected, texts, evidence, metadata
