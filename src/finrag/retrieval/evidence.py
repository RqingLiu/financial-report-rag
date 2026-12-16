"""Source-only context extraction with evidence AND full serialized-prompt budgets."""

import json
from collections import defaultdict

from finrag.agent.planner import PlanRejected
from finrag.agent.policy import check_control
from finrag.answering.generation import answer_messages
from finrag.core.files import digest
from finrag.ingestion.chunk import token_count
from finrag.retrieval.context import assemble, merged, span_overlap
from finrag.retrieval.rerank import source_lines


def fetch_blocks(hits, store):
    ids = sorted({bid for hit in hits for bid in hit.chunk.block_ids})
    blocks = {}
    for start in range(0, len(ids), 200):
        check_control()
        blocks.update(store.blocks(ids[start : start + 200]))
    check_control()
    return blocks


def candidates_for_rerank(hits, blocks, filings):
    result = []
    for hit in hits:
        filing = filings[hit.chunk.document_id]
        result.append(
            {
                "chunk_id": hit.chunk.id,
                "source": {
                    "ticker": filing.ticker,
                    "report_fy": filing.fiscal_year,
                    "period_end": filing.period_end,
                    "filed_at": filing.filed_at,
                    "section": hit.chunk.section,
                },
                "lines": [line["text"] for line in source_lines(hit, blocks)],
            }
        )
    return result


def compact_source(hit, grade, blocks, filing):
    lines = source_lines(hit, blocks)
    wanted = sorted({i - 1 for start, end in grade["l"] for i in range(start, end + 1)})
    if not wanted:
        return None
    spans = [lines[i] for i in wanted]
    table_ids = {s["block_id"] for s in spans if s["kind"] == "table"}
    for bid in table_ids:
        block = blocks[bid]
        cursor = block.start
        # Same header heuristic as ingestion, explicitly not a verified column model.
        for text in block.text.splitlines(keepends=True)[:4]:
            spans.append({"block_id": bid, "start": cursor, "end": cursor + len(text)})
            cursor += len(text)
        # Keep existing short context/title/unit slices next to a selected table.
        for line in lines:
            parent = blocks[line["block_id"]]
            if (
                parent.kind != "table"
                and 0 < block.ordinal - parent.ordinal <= 3
                and token_count(parent.text) <= 150
            ):
                spans.append(line)
    by_block = defaultdict(list)
    for span in spans:
        by_block[span["block_id"]].append((span["start"], span["end"]))
    actual_spans, parts = [], []
    for bid in sorted(by_block, key=lambda b: blocks[b].ordinal):
        block = blocks[bid]
        for start, end in merged(by_block[bid]):
            text = block.text[start - block.start : end - block.start]
            if len(text) != end - start:
                raise PlanRejected("compact_source_slice_invalid")
            actual_spans.append({"block_id": bid, "start": start, "end": end})
            parts.append(text)
    prefix = (
        f"Company: {filing.ticker}; report FY: {filing.fiscal_year}; "
        f"period end: {filing.period_end}; filed: {filing.filed_at}; {filing.form}."
    )
    text = prefix + "\n\n" + "\n\n[...]\n\n".join(parts)
    ephemeral_id = hit.chunk.id + ":excerpt:" + digest(json.dumps(actual_spans))[:8]
    chunk = hit.chunk.model_copy(
        update={
            "id": ephemeral_id,
            "text": text,
            "embedding_text": text,
            "tokens": token_count(text),
            "spans": actual_spans,
            "block_ids": list(dict.fromkeys(s["block_id"] for s in actual_spans)),
        }
    )
    return hit.model_copy(update={"chunk": chunk, "expanded_spans": []}), text


def evidence_records(hits, texts, filings):
    result = []
    for i, hit in enumerate(hits, 1):
        filing = filings[hit.chunk.document_id]
        result.append(
            {
                "citation": f"E{i}",
                "document_id": filing.id,
                "ticker": filing.ticker,
                "fiscal_year": filing.fiscal_year,
                "period_end": filing.period_end,
                "filed_at": filing.filed_at,
                "source_url": filing.source_url,
                "chunk_id": hit.chunk.id,
                "source_spans": [*hit.chunk.spans, *hit.expanded_spans],
                "text": texts[hit.chunk.id],
            }
        )
    return result


def prompt_tokens(data, evidence):
    return token_count(
        json.dumps(answer_messages({**data, "runtime_evidence": evidence}), ensure_ascii=False)
    )


def select_reranked(
    hits,
    grades,
    blocks,
    store,
    filings,
    config,
    data,
    evidence_cap,
    prompt_cap,
    *,
    compact=False,
    balanced=False,
    priority_scores=None,
    max_items=30,
    min_grade=1,
    ungraded_ids=frozenset(),
    recovered_id=None,
    comparison_recovery=False,
):
    original_order = {h.chunk.id: i for i, h in enumerate(hits)}
    remaining = []
    selected, texts, decisions, sources = [], {}, [], {}
    for hit in hits:
        parent_id = hit.chunk.id
        if priority_scores is not None:
            remaining.append(hit)
            continue
        if parent_id == recovered_id or (parent_id in ungraded_ids and parent_id not in grades):
            remaining.append(hit)
            continue
        grade = grades[parent_id]["s"]
        if grade >= min_grade:
            remaining.append(hit)
        elif grade > 0:
            decisions.append({
                "parent_chunk_id": parent_id,
                "decision": "below_context_grade",
                "score": grade,
                "minimum": min_grade,
            })
    used, need_counts, prepared = 0, defaultdict(int), {}
    while remaining and len(selected) < max_items:

        def utility(hit):
            if priority_scores is not None:
                return (-priority_scores[hit.chunk.id], 0, original_order[hit.chunk.id])
            grade = grades.get(hit.chunk.id)
            if grade is None:
                # Keep validated direct evidence first. The intact source passage
                # competes ahead of generic topical context, with no fabricated grade.
                return (-2.5 if hit.chunk.id == recovered_id else 0, 0, original_order[hit.chunk.id])
            novelty = (
                sum(1 / (1 + need_counts[n]) for n in grade["n"]) if balanced else len(grade["n"])
            )
            return (-grade["s"], -novelty, original_order[hit.chunk.id])

        remaining.sort(key=utility)
        parent = remaining.pop(0)
        grade = grades.get(parent.chunk.id)
        if parent.chunk.id not in prepared:
            filing = filings[parent.chunk.document_id]
            if parent.chunk.id == recovered_id:
                prepared[parent.chunk.id] = parent, parent.chunk.embedding_text
            elif compact and grade is not None:
                prepared[parent.chunk.id] = compact_source(parent, grade, blocks, filing)
            else:
                prepared[parent.chunk.id] = assemble(parent, store, filing, config)
        option = prepared[parent.chunk.id]
        if option is None:
            decisions.append({"parent_chunk_id": parent.chunk.id, "decision": "no_selected_lines"})
            continue
        hit, text = option
        spans = [*hit.chunk.spans, *hit.expanded_spans]
        if span_overlap(spans, sources) >= config.overlap_threshold:
            decisions.append({"parent_chunk_id": parent.chunk.id, "decision": "source_overlap"})
            continue
        cost = token_count(text)
        if used + cost > evidence_cap and hit.expanded_spans:
            hit, text = parent, parent.chunk.embedding_text
            spans, cost = hit.chunk.spans, token_count(text)
        if used + cost > evidence_cap:
            decisions.append({"parent_chunk_id": parent.chunk.id, "decision": "evidence_budget"})
            continue
        trial = evidence_records([*selected, hit], {**texts, hit.chunk.id: text}, filings)
        input_tokens = prompt_tokens(data, trial)
        if input_tokens > prompt_cap:
            decisions.append({"parent_chunk_id": parent.chunk.id, "decision": "full_prompt_budget"})
            continue
        selected.append(hit)
        texts[hit.chunk.id] = text
        used += cost
        if grade:
            for n in grade["n"]:
                need_counts[n] += 1
        for span in spans:
            sources.setdefault(span["block_id"], []).append((span["start"], span["end"]))
        recovery = "verified_comparison_source" if comparison_recovery else "intact_source_after_invalid_rerank_range"
        admission = {"selection_method": recovery if parent.chunk.id == recovered_id else "coarse_budget_fallback"}
        if priority_scores is not None:
            admission = {"priority_score": priority_scores[parent.chunk.id]}
        elif grade is not None:
            admission = {"grade": grade}
        decisions.append(
            {
                "parent_chunk_id": parent.chunk.id,
                "context_chunk_id": hit.chunk.id,
                "decision": "selected",
                **admission,
                "tokens": cost,
            }
        )
    decisions.extend(
        {"parent_chunk_id": h.chunk.id, "decision": "item_safety_cap"} for h in remaining
    )
    evidence = evidence_records(selected, texts, filings)
    return (
        selected,
        texts,
        evidence,
        {
            "evidence_tokens": used,
            "evidence_token_cap": evidence_cap,
            "full_prompt_proxy_tokens": prompt_tokens(data, evidence),
            "full_prompt_cap": prompt_cap,
            "selected_items": len(selected),
            "decisions": decisions,
            **({"ungraded_candidates": len(ungraded_ids)} if ungraded_ids else {}),
            "semantic_need_judgments_are": (
                "not provided by crossencoder"
                if priority_scores is not None
                else "model judgments where available; coarse fallback is ungraded"
                if ungraded_ids
                else "model predictions, not verified support"
            ),
        },
    )
