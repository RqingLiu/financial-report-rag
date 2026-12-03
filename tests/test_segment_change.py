from copy import deepcopy

import pytest
from test_planning import filing

from finrag.agent.conversation_planning import ConversationPlanningContext
from finrag.agent.planner import Catalog
from finrag.answering.segment_change import verified_segment_change
from finrag.core.models import Block

TABLE = """| Year Ended
| July 2, 2024 | July 4, 2023
| (In millions of U.S. dollars)
Net revenue: | |
International | |
Analytics | $ | 99 | $ | 120
Total International | 200 | 205
Total net revenue | 700 | 650
Operating income (loss): | |
Analytics | $ | (12) | $ | (20)
Total operating income | 25 | 34"""


@pytest.fixture
def receipts():
    report = filing().model_copy(update={"period_end": "2024-07-02", "filed_at": "2024-08-01"})
    block = Block(id="table", document_id=report.id, ordinal=1, section="Item 8", kind="table",
                  text=TABLE, start=100, end=100 + len(TABLE), locator={})
    data = {
        "inputs": {"original_question": "What was the absolute change?"},
        "conversation_resolution": {"intent": {
            "tickers": [report.ticker], "fact_years": [2023, 2024], "metric": "operating income",
            "business_scope": "Analytics", "history_source_turn_ids": ["prior-turn"],
        }},
        "plan": {"as_of": "2025-01-01", "needs": [{"id": "n1"}],
                 "companies": [{"ticker": report.ticker, "report_years": [2024]}]},
        "runtime_evidence": [{"document_id": report.id, "citation": "E2", "text": TABLE,
                              "source_spans": [{"block_id": block.id, "start": block.start,
                                                "end": block.end}]}],
    }
    history = ConversationPlanningContext(
        latest_focus_turn_id="prior-turn",
        latest_focus={
            "question": "What was the operating income?",
            "tickers": [report.ticker], "fact_years": [2023], "metric": "operating profit",
            "business_scope": "Analytics",
        },
    )
    return data, history, Catalog([report]), block


def test_segment_change_preserves_metric_sign_and_sorts_actual_dates(receipts):
    data, history, catalog, block = receipts
    result = verified_segment_change(data, history, catalog, lambda _: [{"payload": block.model_dump()}])
    assert "operating income rose by **8 million USD**" in result["answer"]
    assert result["arithmetic_audit"]["results"][0]["value"] == "8"
    section, = result["structured_answer"]["sections"]
    assert section["citations"] == ["E2"]
    assert "2024-07-02" in section["answer"] and "2023-07-04" in section["answer"]
    data["conversation_resolution"]["intent"]["metric"] = "revenue"
    assert verified_segment_change(data, history, catalog, lambda _: pytest.fail("metric switch")) is None
    history.latest_focus.metric = "sales"
    result = verified_segment_change(data, history, catalog, lambda _: [{"payload": block.model_dump()}])
    assert "revenue fell by **21 million USD**" in result["answer"]
    assert result["arithmetic_audit"]["results"][0]["value"] == "-21"


@pytest.mark.parametrize("question", [
    "What was the absolute change, and why?",
    "What was the percentage change?",
    "这项从前一年到 FY27 是升还是降？",
])
def test_other_intents_do_not_query_source_blocks(receipts, question):
    data, history, catalog, _ = receipts
    data["inputs"]["original_question"] = question
    assert verified_segment_change(data, history, catalog, lambda _: pytest.fail("out of scope")) is None


def test_segment_change_rejects_uncited_spans_and_conflicting_comparatives(receipts):
    data, history, catalog, block = receipts
    conflicting = block.model_copy(update={"id": "other", "text": TABLE.replace("(12)", "(15)")})
    item = deepcopy(data["runtime_evidence"][0])
    item.update(citation="E3", text=conflicting.text)
    item["source_spans"][0]["block_id"] = conflicting.id
    data["runtime_evidence"].append(item)
    rows = [{"payload": item.model_dump()} for item in (block, conflicting)]
    assert verified_segment_change(data, history, catalog, lambda _: rows) is None
    data["runtime_evidence"].pop()
    data["runtime_evidence"][0]["source_spans"][0]["end"] -= 1
    assert verified_segment_change(data, history, catalog, lambda _: rows) is None
    data["runtime_evidence"][0]["source_spans"][0]["end"] += 1
    data["plan"]["as_of"] = "2024-07-31"
    assert verified_segment_change(data, history, catalog, lambda _: pytest.fail("future filing")) is None
