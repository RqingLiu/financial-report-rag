from types import SimpleNamespace

import pytest
from test_planning import filing
from test_segment_change import TABLE

from finrag.agent.comparison_memory import comparison_after_turn
from finrag.agent.conversation_planning import ConversationPlanningContext
from finrag.agent.pinned_business_table import (
    CHANGE,
    NAMED_ROW,
    PRIOR_FY,
    pinned_table_question,
    reuse_pinned_business_table,
)
from finrag.agent.planner import Catalog, Request
from finrag.agent.state import ResolvedIntent, SavedComparison, TurnInput, TurnResult
from finrag.core.models import Block


@pytest.fixture
def evidence():
    doc = filing("NOVA", 2024).model_copy(
        update={
            "period_end": "2024-07-02",
            "filed_at": "2024-08-01",
            "sha256": "a" * 64,
        }
    )
    block = Block(
        id="note-table",
        document_id=doc.id,
        ordinal=1,
        section="Item 8",
        kind="table",
        text=TABLE,
        start=100,
        end=100 + len(TABLE),
        locator={},
    )
    store = SimpleNamespace(
        catalog=lambda: Catalog([doc]),
        publication=lambda _: {"signature": "fixed-publication"},
        block_payloads=lambda _: [{"payload": block.model_dump()}],
    )
    store.doc_id = doc.id
    initial = TurnResult(
        outcome="answered",
        answer="财年结束日为 2024-07-02[E2]。",
        resolved_intent=ResolvedIntent(
            question="这份年报哪天结束？",
            tickers=[doc.ticker],
            fact_years=[2024],
            metric="财年结束日",
        ),
        report_document_ids=[doc.id],
        presentation={
            "as_of": "2025-01-01",
            "statements": ["财年结束日为 2024-07-02[E2]。"],
            "citations": {
                "E2": {
                    "document_id": doc.id,
                    "document_hash": doc.sha256,
                    "publication_id": "fixed-publication",
                    "chunk_id": "original",
                    "spans": [{"block_id": block.id, "start": block.start, "end": block.end}],
                }
            },
        },
    )
    return initial, store


def prepared(question, prior, *, cutoff="2025-01-01"):
    return SimpleNamespace(
        request=Request(question=question, as_of=cutoff),
        planning_context=ConversationPlanningContext(
            latest_focus=prior.result.resolved_intent,
            latest_focus_turn_id=prior.id,
        ),
        presentation_prior=prior,
    )


def test_reuses_the_same_table_for_an_amount_prior_year_and_change(evidence):
    result, store = evidence
    saved = SavedComparison.model_validate(
        {
            "basis": {
                "ticker": "NOVA",
                "metric": "分部经营利润",
                "business_scope": "Unrelated",
                "base_fiscal_year": 2023,
                "presentation": "restated",
                "source_document_id": store.doc_id,
            },
            "confirmed_in_turn_id": "older",
        }
    )
    for index, (question, reason, value) in enumerate(
        [
            ("在表里营收多少？", None, None),
            ("这张表中 Analytics FY24 经营利润多少？", NAMED_ROW, "-12"),
            ("这一项上一财年呢？", PRIOR_FY, "-20"),
            ("再给个差额。", CHANGE, "8"),
        ],
        1,
    ):
        source = SimpleNamespace(id=f"p{index}", result=result)
        calc = reuse_pinned_business_table(prepared(question, source), store)
        if reason is None:
            assert calc is None
            continue
        result, cited, generation = calc
        assert result.reason == reason and result.source_turn_ids == [source.id]
        assert cited["citation"] == "E2" and len(result.presentation.citations) == 1
        if reason == CHANGE:
            assert generation["arithmetic_audit"]["results"][0]["value"] == value
            assert result.resolved_intent.fact_years == [2023, 2024]
        else:
            assert generation["source_value"]["amount"] == value
        turn = SimpleNamespace(
            id=f"a{index}",
            input=TurnInput(
                raw_message=question,
                expected_revision=index - 1,
                client_key=f"client-{index}",
            ),
        )
        assert comparison_after_turn(saved, turn, result) == saved


def test_missing_date_changed_cutoff_or_compound_request_falls_back(evidence):
    result, store = evidence
    source = SimpleNamespace(id="previous", result=result)
    question = "这张表里 FY24 Analytics 的营收是多少？"
    assert pinned_table_question(question)
    assert (
        reuse_pinned_business_table(prepared(question, source, cutoff="2024-12-31"), store) is None
    )
    store.publication = lambda _: {"signature": "changed"}
    assert reuse_pinned_business_table(prepared(question, source), store) is None
    assert not pinned_table_question(question + "再看看利润率。")
    assert not pinned_table_question("这张表里 Analytics 和 Services FY24 营收多少？")
    assert reuse_pinned_business_table(prepared("它前一年呢？", source), store) is None
