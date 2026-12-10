import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_planning import filing

from finrag.agent.conversation import prepare_research_turn
from finrag.agent.inventory_followup import (
    BOUNDARY_VERSION,
    inventory_quarter_boundary,
    quarter_question,
)
from finrag.agent.planner import Catalog, Request
from finrag.agent.policy import RunControl, bind_control
from finrag.agent.state import Conversation, PresentationSpan, ResolvedIntent, TurnResult
from finrag.answering.inventory_days import (
    VERSION,
    bind_inventory_days,
    inventory_days,
    verified_inventory_days,
)
from finrag.core.models import Block
from finrag.core.tracing import Trace
from finrag.evaluation.conversation_live import execute_with_presentation, new_turn
from finrag.financial.workflow import FinancialTurnExecutor
from finrag.serving.config import ServingConfig


@pytest.fixture
def source():
    prior = filing("ORION", 2024, "2024-03-01").model_copy(
        update={"period_end": "2024-01-28", "sha256": "a" * 64}
    )
    now = filing("ORION", 2025, "2025-03-01").model_copy(
        update={"period_end": "2025-02-02", "sha256": "b" * 64}
    )
    tables = [
        (prior, "Consolidated Balance Sheets",
         "As of | January 28, 2024 | January 29, 2023\nInventories | $ | 250 | $ | 200"),
        (now, "Consolidated Statements of Financial Position",
         "As of | February 2, 2025 | January 28, 2024\nInventories | $ | 300 | $ | 250"),
        (now, "Consolidated Statements of Operations",
         "For the year ended | February 2, 2025 | January 28, 2024\nCost of sales | 1,300 | 1,000"),
    ]
    by_id, evidence = {}, []
    for i, (doc, title, table) in enumerate(tables, 1):
        spans, texts = [], []
        for j, (kind, text) in enumerate((
            ("text", title), ("text", "(In millions of U.S. dollars)"), ("table", table),
        )):
            ident = f"{i}-{j}"
            start = i*1000+j*200
            block = Block(
                id=ident, document_id=doc.id, ordinal=i*10+j, kind=kind, section="Item 8",
                text=text, start=start, end=start+len(text), locator={},
            )
            by_id[block.id] = {"payload": block.model_dump()}
            spans.append(PresentationSpan(block_id=block.id, start=block.start, end=block.end).model_dump())
            texts.append(text)
        evidence.append({"citation": f"E{i}", "document_id": doc.id, "source_spans": spans,
                         "text": "\n\n".join(texts), "chunk_id": f"chunk-{i}"})
    doc_set = {doc.id: doc for doc in (prior, now)}
    return doc_set, by_id, evidence


def test_inventory_days_recomputes_each_actual_period_from_consolidated_statements(source):
    filings, blocks, evidence = source
    rows = inventory_days(evidence, filings, lambda ids: [blocks[k] for k in ids], [2024, 2025])
    assert [v["fiscal_days"] for v in rows] == [364, 371]
    assert rows[0]["inventory_days"].startswith("81.9")
    assert rows[1]["inventory_days"].startswith("78.480769")
    assert rows[0]["opening_balance"] == "200" and rows[1]["opening_balance"] == "250"


@pytest.mark.parametrize("mode", ["conflicting_overlap", "wrong_scale", "sign", "partial", "week_conflict"])
def test_inventory_days_requires_compatible_verified_operands(source, mode):
    filings, blocks, evidence = source
    if mode == "week_conflict":
        doc = next(d for d in filings.values() if d.fiscal_year == 2025)
        text = "Fiscal 2025 contained 52 weeks."
        block = Block(id="note", document_id=doc.id, ordinal=9, kind="text", section="Item 7",
                      text=text, start=0, end=len(text), locator={})
        blocks["note"] = {"payload": block.model_dump()}
        evidence[-1]["source_spans"].append({"block_id": "note", "start": 0, "end": block.end})
        evidence[-1]["text"] += "\n\n" + text
    elif mode == "partial":
        evidence[-1]["source_spans"] = evidence[-1]["source_spans"][:-1]
    else:
        ident, old, new = {
            "conflicting_overlap": ("1-2", "250", "251"),
            "wrong_scale": ("1-1", "millions", "thousands"),
            "sign": ("3-2", "1,300", "(1,300)"),
        }[mode]
        payload = blocks[ident]["payload"]
        before = payload["text"]
        payload["text"] = before.replace(old, new)
        payload["end"] = payload["start"] + len(payload["text"])
        item = next(e for e in evidence if any(s["block_id"] == ident for s in e["source_spans"]))
        item["text"] = item["text"].replace(before, payload["text"])
        next(s for s in item["source_spans"] if s["block_id"] == ident)["end"] = payload["end"]
    assert inventory_days(evidence, filings, lambda ids: [blocks[k] for k in ids], [2024, 2025]) is None


@pytest.mark.parametrize("need_count", (1, 2, 3))
def test_quarter_boundary_uses_delivered_source_pins_without_search(source, need_count):
    filings, blocks, evidence = source
    catalog = Catalog(list(filings.values()))
    store = SimpleNamespace(
        catalog=lambda: catalog, publication=lambda _: {"signature": "pin"},
        block_payloads=lambda ids: [blocks[k] for k in ids],
    )
    conversation = Conversation(id="test", owner_id="owner", default_as_of="2026-07-01", created_at="test")
    result = TurnResult(
        outcome="answered", answer="Inventory balances rose.",
        resolved_intent=ResolvedIntent(
            question="Did ending inventory rise?", tickers=["ORION"],
            fact_years=[2024, 2025], metric="ending inventory", business_scope="consolidated",
        ),
    )
    init = new_turn(conversation, 1, {"turn_id": "init", "message": result.resolved_intent.question})
    init = init.model_copy(update={"status": "completed", "result": result})
    ord_turn = new_turn(conversation, 2, {"turn_id": "annual", "message": "Compare annual inventory days."})
    prepared = prepare_research_turn(conversation, ord_turn, [init], presentation_reuse=True)
    intent = result.resolved_intent.model_copy(update={
        "question": ord_turn.input.raw_message, "metric": "inventory days",
        "history_source_turn_ids": ["init"],
    })
    annual = verified_inventory_days(
        {"inputs": {"original_question": ord_turn.input.raw_message},
         "plan": {"companies": [{"ticker": "ORION", "report_years": [2024, 2025]}],
                  "needs": [{"id": f"n{i}"} for i in range(1, need_count + 1)], "as_of": "2026-07-01"},
         "conversation_resolution": {"intent": intent.model_dump()}, "runtime_evidence": evidence},
        prepared.planning_context, catalog, store.block_payloads,
    )
    assert annual["prompt_version"] == VERSION and "81.90" in annual["answer"] and "78.48" in annual["answer"]
    assert len(annual["structured_answer"]["sections"]) == 1
    assert len(annual["arithmetic_audit"]["supporting_need_ids"]) == need_count
    delivered = TurnResult(
        outcome="answered", answer=annual["answer"], resolved_intent=intent, prompt_id=VERSION,
        report_document_ids=list(filings), presentation={
            "as_of": "2026-07-01", "statements": [annual["answer"]],
            "citations": {
                item["citation"]: {
                    "document_id": item["document_id"], "document_hash": filings[item["document_id"]].sha256,
                    "publication_id": "pin", "chunk_id": item["chunk_id"], "spans": item["source_spans"],
                } for item in evidence
            },
        },
    )
    ord_turn = ord_turn.model_copy(update={"status": "completed", "result": delivered})
    follow = new_turn(conversation, 3, {
        "turn_id": "followup", "message": "Can we tell which quarter inventory days turned? Use only these annual reports.",
    })
    pending = prepare_research_turn(conversation, follow, [init, ord_turn], presentation_reuse=True)
    trace = execute_with_presentation(
        pending, follow, ServingConfig(verified_inventory_days=True, presentation_reuse=True), store, None, None,
    )
    assert trace["agent"]["outcome"] == "insufficient_evidence"
    assert trace["generation"]["prompt_version"] == BOUNDARY_VERSION
    assert "consecutive quarter-end inventory" in trace["generation"]["answer"]
    assert not trace["generation"]["model_called"]
    changed_cutoff = pending.request.model_copy(update={"as_of": "2026-06-01"})
    assert inventory_quarter_boundary(replace(pending, request=changed_cutoff), store) is None
    assert quarter_question("Can we tell which quarter inventory days turned? Use the quarterly filings.") is None


@pytest.mark.parametrize("mode", ("eligible", "model_selected", "before_filing", "amended"))
def test_supervisor_dispatches_bound_inventory_days(source, mode, monkeypatch, tmp_path):
    filings, blocks, _ = source
    current = next(doc for doc in filings.values() if doc.fiscal_year == 2025)
    amendments = [
        current.model_copy(update={"id": "amended", "form": "10-K/A", "filed_at": "2025-03-15"})
    ] if mode == "amended" else []
    catalog = Catalog([*filings.values(), *amendments])
    looked_up = []

    def statement_blocks(document_id, titles):
        assert "consolidated statements of operations" in titles
        looked_up.append(document_id)
        return [row for row in blocks.values() if row["payload"]["document_id"] == document_id]

    store = SimpleNamespace(
        catalog=lambda: catalog, publication=lambda _: {"signature": "pin"},
        source_statement_blocks=statement_blocks, block_payloads=lambda ids: [blocks[k] for k in ids],
    )
    cutoff = "2025-02-28" if mode == "before_filing" else "2026-07-01"
    conversation = Conversation(id="test", owner_id="owner", default_as_of=cutoff, created_at="test")
    question = ("ORION FY2025 的货大概压多少天才转掉？" if mode == "model_selected"
                else "请帮我查 ORION FY2025 的存货周转天数。")
    turn = new_turn(conversation, 1, {"turn_id": "days", "message": question})
    prepared = prepare_research_turn(conversation, turn, [])
    config = ServingConfig(verified_inventory_days=True)

    def generate(messages, *, purpose, **kwargs):
        assert purpose == "supervisor_planning"
        return {"answer": json.dumps({
            "intent": {"question": question, "tickers": ["ORION"], "fact_years": [2025],
                       "metric": "inventory_days", "business_scope": "consolidated"},
            "retained_result_ids": [],
            "research": {
                "action": "retrieve", "as_of": cutoff, "period_basis": "fact_fy",
                "companies": [{"ticker": "ORION", "source_mention": "ORION", "report_years": [2025]}],
                "needs": [{"id": "n1", "description": "Inventory days", "source_quote": question}],
                "tasks": [{"id": "t1", "need_ids": ["n1"], "tickers": ["ORION"],
                           "dense_queries": ["inventory days ratio CALC"], "keywords": ["inventory", "cost of sales"]}],
                "period_interpretation": "Explicit fiscal year",
                "temporal_scope": {"analysis_period": "FY2025", "source": "user_question",
                                   "source_quote": "FY2025", "rationale": "Explicit fiscal year"},
            },
            "data": {"tool": {"operation": "inventory_days", "targets": [{"ticker": "ORION", "year": 2025}]},
                     "need_ids": ["n1"]},
        }), "finish_reason": "stop"}

    monkeypatch.setattr("finrag.financial.workflow.ROOT", tmp_path)
    model = SimpleNamespace(generate=generate) if mode == "model_selected" else None
    executor = FinancialTurnExecutor(SimpleNamespace(store=store, config=config, model=model), supervised=True)
    trace = Trace(turn.id, {})
    control = RunControl(turn.id, config.run_policy, provider_calls_enabled=False)
    with bind_control(control):
        result = executor(prepared, turn, trace, control)
    assert [stage["name"] for stage in trace.data["stages"] if stage["name"] != "llm_call"] == [
        "financial_plan", "supervisor", "financial_data", "financial_review_data", "financial_join",
    ]
    assert not control.provider_calls and control.model_calls == (1 if model else 0)
    if mode in {"eligible", "model_selected"}:
        assert looked_up == [current.id]
        assert result.outcome == "answered" and result.presentation and "78.48" in result.answer
        assert trace.data["generation"]["arithmetic_audit"]["rows"][0]["fiscal_days"] == 371
    else:
        assert not looked_up and not result.presentation
        assert result.outcome == "insufficient_evidence" and "78.48" not in result.answer


@pytest.mark.parametrize("question", (
    "Calculate ORION inventory days for FY2025 using 365 days.",
    "ORION FY2025 Q3 inventory days",
    "ORION FY2025 inventory days and explain the gross margin change.",
))
def test_inventory_days_does_not_override_other_objectives(source, question):
    filings, _, _ = source
    request = Request(question=question, as_of="2026-07-01")
    assert bind_inventory_days(request, None, Catalog(list(filings.values()))) is None
