from types import SimpleNamespace

import pytest
from test_planning import filing

from finrag.agent import market_share
from finrag.agent.conversation_planning import ConversationPlanningContext
from finrag.agent.planner import Catalog, Request
from finrag.core.models import Block


@pytest.mark.parametrize(
    ("question", "count"),
    [
        ("以三家公司收入之和作分母，能算市场份额吗？", 3),
        ("把这三家的收入加总当作分母，可以计算市场份额吗？", 3),
        ("用两家加起来当分母，能直接给我市场占有率吗？", 2),
        (
            "Can we use those two companies' combined revenue as the denominator for market share?",
            2,
        ),
        ("用两家加起来当分母，能直接给我市场占有率和估算值吗？", None),
        ("只算这两家合计内的占比", None),
    ],
)
def test_scope_of_denominator_question(question, count):
    assert market_share.proposed_denominator(question) == count


@pytest.fixture
def prior_comparison(monkeypatch):
    docs = [
        filing("NOVA", 2024).model_copy(update={"period_end": "2024-03-31"}),
        filing("ORBIT", 2025).model_copy(
            update={"period_end": "2025-06-30", "filed_at": "2025-08-30"}
        ),
    ]
    captions = [
        "The following table summarizes net revenue and operating income by segment.",
        "The following table summarizes revenue by specialized markets.",
    ]
    tables = [
        (
            "| Year Ended\n| Mar 31, 2024 | Apr 2, 2023\n| (In millions)\n"
            "Net revenue:\nCommercial | $ | 100 | $ | 80\nTotal net revenue | $ | 120 | $ | 100"
        ),
        (
            "| Year Ended\n| Jun 30, 2025 | Jun 30, 2024\nRevenue by End Market: | (In millions)\n"
            "Commercial | $ | 180 | $ | 72\nOther | $ | 20 | $ | 17"
        ),
    ]
    rows, evidence = {}, {}
    for index, (doc, table, caption) in enumerate(zip(docs, tables, captions, strict=True), 1):
        blocks = [
            Block(
                id=f"{doc.id}caption",
                document_id=doc.id,
                ordinal=1,
                section="Item 8",
                kind="text",
                text=caption,
                start=0,
                end=len(caption),
                locator={},
            ),
            Block(
                id=f"{doc.id}table",
                document_id=doc.id,
                ordinal=2,
                section="Item 8",
                kind="table",
                text=table,
                start=1000,
                end=1000 + len(table),
                locator={},
            ),
        ]
        evidence[f"E{index}"] = {
            "document_id": doc.id,
            "ticker": doc.ticker,
            "fiscal_year": doc.fiscal_year,
            "text": caption + "\n\n" + table,
            "source_spans": [{"block_id": b.id, "start": b.start, "end": b.end} for b in blocks],
        }
        rows.update({b.id: {"payload": b.model_dump()} for b in blocks})
    monkeypatch.setattr(market_share, "rehydrate", lambda *_: evidence)
    prepared = SimpleNamespace(
        request=Request(
            question="用两家加起来当分母，能直接给我市场占有率吗？", as_of="2026-01-01"
        ),
        planning_context=ConversationPlanningContext(
            latest_focus_turn_id="previous",
            latest_focus={
                "question": "比较两家 Commercial 业务收入",
                "tickers": ["NOVA", "ORBIT"],
                "fact_years": [2024, 2025],
                "metric": "收入",
                "business_scope": "Commercial",
            },
        ),
        presentation_prior=SimpleNamespace(
            id="previous",
            result=SimpleNamespace(
                outcome="answered",
                error_code=None,
                presentation=object(),
                report_document_ids=[doc.id for doc in docs],
            ),
        ),
    )
    store = SimpleNamespace(
        catalog=lambda: Catalog(docs),
        block_payloads=lambda ids: [rows[x] for x in ids],
    )
    return prepared, store, evidence


def test_bound_disclosure_explains_mixed_basis_and_never_calculates_a_ratio(prior_comparison):
    prepared, store, _ = prior_comparison
    result, cited = market_share.market_share_boundary(prepared, store)
    assert result.outcome == "insufficient_evidence"
    assert result.source_turn_ids == ["previous"]
    assert {e["citation"] for e in cited} == {"E1", "E2"}
    assert "报告分部收入[E1]" in result.answer and "终端市场收入[E2]" in result.answer
    assert "2024-03-31" in result.answer and "2025-06-30" in result.answer
    assert "全市场总额" in result.answer and "%" not in result.answer
    assert result.pending_action == "clear"


def test_falls_back_for_missing_source_and_different_company_count(prior_comparison):
    prepared, store, evidence = prior_comparison
    evidence.pop("E2")
    assert market_share.market_share_boundary(prepared, store) is None
    prepared.request.question = "把这三家的收入加总当作分母，可以计算市场份额吗？"
    assert market_share.market_share_boundary(prepared, store) is None
