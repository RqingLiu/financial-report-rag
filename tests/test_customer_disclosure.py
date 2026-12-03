from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_planning import filing

from finrag.agent.conversation import prepare_research_turn
from finrag.agent.customer_disclosure import REASON, customer_end_use, customer_use_request
from finrag.agent.planner import Catalog
from finrag.agent.state import Conversation, ResolvedIntent, TurnResult
from finrag.core.models import Block
from finrag.evaluation.conversation_live import execute_with_presentation, new_turn
from finrag.serving.config import ServingConfig


@pytest.fixture
def disclosure():
    doc = filing("ORION", 2024, "2025-02-04").model_copy(update={"sha256": "a" * 64})
    other = filing("OTHER", 2024, "2025-02-05").model_copy(update={"sha256": "b" * 64})
    prose = [
        (
            "We refer to customers who purchase products directly from Orion as direct customers. "
            "We refer to indirect customers as those who purchase products through our direct customers."
        ),
        (
            "Direct Customers – In fiscal year 2024, sales to one direct customer accounted for 16.5% "
            "of total revenue and sales to two direct customers each represented 11% of total revenue."
        ),
    ]
    blocks = [
        Block(id=str(i), document_id=doc.id, ordinal=i, kind="text", section="Item 8",
              text=text, start=i * 1000, end=i * 1000 + len(text), locator={})
        for i, text in enumerate(prose)
    ]
    rows = {b.id: {"payload": b.model_dump()} for b in blocks}
    reads = []

    def read(document_id):
        assert document_id == doc.id
        reads.append(document_id)
        return list(rows.values())

    store = SimpleNamespace(
        catalog=lambda: Catalog([doc, other]), publication=lambda _: {"signature": "signature"},
        source_customer_disclosures=read, block_payloads=lambda ids: [rows[k] for k in ids],
    )
    conversation = Conversation(id="test", owner_id="owner", default_as_of="2026-08-01", created_at="test")
    older = new_turn(conversation, 1, {"turn_id": "prior", "message": "Orion 的直接客户是终端用户还是渠道？"})
    earlier_result = TurnResult(
        outcome="partial_answer", answer="按采购路径披露了一些客户。",
        report_document_ids=[doc.id],
        resolved_intent=ResolvedIntent(
            question=older.input.raw_message, tickers=[doc.ticker],
            fact_years=[2023, 2024], metric="大客户性质", business_scope="公司整体",
        ),
    )
    older = older.model_copy(update={"status": "completed", "result": earlier_result})
    return doc, conversation, older, store, rows, reads


def prepared(disclosure, message):
    _, conversation, older, *_ = disclosure
    turn = new_turn(conversation, 2, {"turn_id": "followup", "message": message})
    return turn, prepare_research_turn(conversation, turn, [older], presentation_reuse=True)


def test_customer_disclosure_keeps_one_issuer_and_preserves_the_reported_count(disclosure):
    doc, _, _, store, _, reads = disclosure
    turn, pending = prepared(
        disclosure, "I mean the three direct customers from FY2024. Can we tell if they are end users?"
    )
    trace = execute_with_presentation(
        pending, turn, ServingConfig(presentation_reuse=True, verified_customer_disclosure=True),
        store, None, None,
    )
    result = TurnResult.model_validate(trace["presentation_run_receipt"])
    assert result.reason == REASON and result.outcome == "insufficient_evidence"
    assert result.report_document_ids == reads == [doc.id] and result.source_turn_ids == ["prior"]
    assert result.resolved_intent.fact_years == [2024] and result.resolved_intent.tickers == [doc.ticker]
    assert "16.5%, 11%, and 11%" in result.answer
    assert len(trace["runtime_evidence"]) == 2
    assert not trace["generation"]["model_called"]


@pytest.mark.parametrize(
    "question",
    [
        "Compare Orion and Other FY2024. Are they end users?",
        "FY24 那两个业务。它们是不是最终用户？",
        "FY24 那三家。能确定是不是最终用户，还要告诉我股东是谁？",
        "FY24 那三家。它们营收怎么样？",
    ],
)
def test_customer_disclosure_does_not_capture_other_issuer_or_another_question(question):
    assert customer_use_request(question) is None


@pytest.mark.parametrize("case", ["count", "excluded", "cutoff", "conflict", "receivables"])
def test_customer_disclosure_rejects_incompatible_scope_and_conflicting_disclosures(disclosure, case):
    doc, _, _, store, rows, reads = disclosure
    count = "两" if case == "count" else "三"
    _, pending = prepared(disclosure, f"FY24 那{count}家。不要猜身份，能判断是否为终端用户？")
    if case in {"cutoff", "excluded"}:
        update = {"as_of": "2024-02-01"} if case == "cutoff" else {
            "confirmed_context": {"excluded_tickers": [doc.ticker]},
        }
        pending = replace(pending, request=pending.request.model_copy(update=update))
    elif case == "receivables":
        rows["1"]["payload"]["text"] = rows["1"]["payload"]["text"].replace("total revenue", "receivables")
    elif case == "conflict":
        data = {**rows["1"]["payload"], "id": "conflict", "ordinal": 2}
        data["text"] = data["text"].replace("16.5%", "19.8%")
        rows["conflict"] = {"payload": data}
    assert pending.customer_disclosure
    assert customer_end_use(pending, store) is None
    assert reads == ([] if case in {"cutoff", "excluded"} else [doc.id])


def test_customer_disclosure_reads_report_date_column_in_captioned_table(disclosure):
    _, _, _, store, rows, _ = disclosure
    row = rows["1"]["payload"]
    row["text"] = "Sales to direct customers which represented 10% or more of total revenue are presented in the following table:"
    row["end"] = row["start"] + len(row["text"])
    table = (
        "| Year Ended\n | Jan 27, 2023 |  | Jan 28, 2024\n"
        "Direct Customer A | 35 | % | 16.5 | %\n"
        "Direct Customer B | 50 | % | 11 | %\n"
        "Direct Customer C | * | 11 | %\n"
        "Direct Customer D | 12 | % | *"
    )
    rows["2"] = {
        "payload": {**row, "id": "2", "ordinal": 2, "kind": "table", "text": table,
                    "start": 2000, "end": 2000 + len(table)},
    }
    _, pending = prepared(disclosure, "FY24 的这三家客户。能看出是不是最终用户？")
    result, evidence, _ = customer_end_use(pending, store)
    assert "16.5%、11%、11%" in result.answer and "35%" not in result.answer
    assert [span["block_id"] for span in evidence[0]["source_spans"]] == ["1", "2"]


def test_an_undefined_or_indirect_customer_group_does_not_become_direct(disclosure):
    _, _, _, store, _, reads = disclosure
    _, pending = prepared(disclosure, "FY24 的这三家客户。能看出是不是最终用户？")
    context = pending.planning_context
    for question in ("都是什么类型的客户？", "这间接客户通过谁买货？", "不是直接客户，他们通过谁买货？"):
        revised = context.model_copy(update={"recent_users": [
            context.recent_users[-1].model_copy(update={"question": question}),
        ]})
        assert customer_end_use(replace(pending, planning_context=revised), store) is None
    assert not reads
