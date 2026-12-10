"""Run a typed annual inventory-days calculation on published statement rows."""

from finrag.agent.presentation import rehydrate_citations
from finrag.agent.published_segment import finalize
from finrag.agent.state import (
    Outcome,
    PresentationCitation,
    PresentationSpan,
    ResolvedIntent,
    TurnResult,
)
from finrag.answering.inventory_days import (
    STATEMENT_WINDOWS,
    VERSION,
    InventoryDaysCall,
    inventory_days,
    inventory_filings,
    missing_inventory_days,
    render_answer,
)
from finrag.core.models import Block


def run_inventory_days(task: InventoryDaysCall, request, store, catalog):
    filings = inventory_filings(task, catalog, request)
    if not filings:
        return unavailable(task, request, "no_unambiguous_annual_filings")

    blocks, pins = {}, {}
    for document in filings.values():
        publication = store.publication(document.id)
        if not publication:
            return unavailable(task, request, "publication_unavailable")
        for row in store.source_statement_blocks(document.id, STATEMENT_WINDOWS):
            block = Block.model_validate(row["payload"])
            if block.document_id != document.id or not 0 < len(block.text) <= 16000:
                return unavailable(task, request, "statement_block_invalid")
            blocks[block.id] = row
            pins[f"E{len(pins) + 1}"] = PresentationCitation(
                document_id=document.id, document_hash=document.sha256, publication_id=publication["signature"],
                chunk_id=block.id, spans=[PresentationSpan(block_id=block.id, start=block.start, end=block.end)],
            )

    admitted = rehydrate_citations(pins, request, store) if pins else None
    evidence = [{"citation": key, **item} for key, item in (admitted or {}).items()]
    rows = inventory_days(evidence, filings, lambda keys: [blocks[key] for key in keys], task.fact_years)
    if not rows:
        return unavailable(task, request, "operands_unverified")

    answer = render_answer("n1", rows, task.ticker, request.question.isascii())
    used = set(answer["structured_answer"]["sections"][0]["citations"])
    history = [task.history_source_turn_id] if task.history_source_turn_id else []
    intent = ResolvedIntent(
        question=request.question.strip(), tickers=[task.ticker], fact_years=list(task.fact_years),
        metric="inventory days", business_scope=task.scope, formula=task.formula,
        unit="days", history_source_turn_ids=history,
    )
    return finalize(
        request, intent, "verified_inventory_days", answer["answer"],
        [item for item in evidence if item["citation"] in used], {key: pins[key] for key in pins if key in used},
        task.history_source_turn_id, audit={**answer["arithmetic_audit"], "tool": task.model_dump(mode="json")},
        version=VERSION, source="src/finrag/financial/inventory_turnover.py", route="financial_tools",
    )


def unavailable(task, request, reason):
    generation = missing_inventory_days("n1", request.question, reason, task)
    return TurnResult(
        outcome=Outcome.INSUFFICIENT, answer=generation["answer"], reason=reason, resolved_question=request.question,
        route="financial_tools", prompt_id=VERSION,
    ), [], generation
