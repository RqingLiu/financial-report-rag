import pytest
from test_planning import filing

from finrag.agent.conversation_planning import ConversationPlanningContext
from finrag.agent.planner import Catalog
from finrag.answering.inventory_bridge import verified_inventory_bridge
from finrag.core.models import Block


@pytest.fixture
def receipts():
    report = filing()
    sources = (
        (10, "Item 7", "text", "All tabular dollar amounts are in millions."),
        (
            11,
            "Item 7",
            "text",
            (
                "Consolidated gross margin improved from 2023 to 2024 primarily due to "
                "higher average selling prices and lower manufacturing costs."
            ),
        ),
        (
            12,
            "Item 7",
            "text",
            (
                "The consolidated gross margin impact reflects write-down charges, "
                "offset by lower costs on inventory written down in prior periods."
            ),
        ),
        (
            13,
            "Item 7",
            "table",
            (
                "For the year ended | 2024 | 2023\n"
                "Provision to write down inventories to net realizable value | $ | — | $ | (60)\n"
                "Lower costs from the sale of inventory written down in prior periods | 10 | 20\n"
                "Net impact | $ | 10 | $ | (40)"
            ),
        ),
        (61, "Item 8", "heading", "Consolidated Statements of Income"),
        (62, "Item 8", "text", "(In millions of U.S. dollars)"),
        (
            63,
            "Item 8",
            "table",
            (
                "For the year ended | January 28, 2024 | January 29, 2023\n"
                "Net sales | $ | 900 | $ | 700\n"
                "Gross profit | 300 | 100"
            ),
        ),
    )
    blocks = {
        str(i): Block(
            id=str(i),
            document_id=report.id,
            ordinal=i,
            section=section,
            kind=kind,
            text=text,
            start=i * 1000,
            end=i * 1000 + len(text),
            locator={},
        )
        for i, section, kind, text in sources
    }
    evidence = [
        {
            "document_id": report.id,
            "citation": f"E{i}",
            "text": b.text,
            "source_spans": [{"block_id": b.id, "start": b.start, "end": b.end}],
        }
        for i, b in blocks.items()
    ]
    focus = {
        "question": "合并毛利变了多少？",
        "tickers": [report.ticker],
        "fact_years": [2023, 2024],
        "metric": "毛利额",
        "business_scope": "公司整体",
    }
    context = ConversationPlanningContext(latest_focus=focus, latest_focus_turn_id="prior")
    data = {
        "inputs": {"original_question": "毛利改善中多少来自前期存货减值释放？"},
        "plan": {
            "as_of": "2025-01-01",
            "needs": [{"id": "n1"}],
            "companies": [{"ticker": report.ticker, "report_years": [2024]}],
        },
        "conversation_resolution": {
            "intent": {
                **focus,
                "metric": "存货减值对毛利的影响",
                "history_source_turn_ids": ["prior"],
            }
        },
        "runtime_evidence": evidence,
    }
    return data, context, Catalog([report]), blocks


def read_from(blocks):
    return lambda ids: [{"payload": blocks[key].model_dump()} for key in ids]


def test_inventory_bridge_calculates_change_share_and_residual(receipts):
    data, context, catalog, blocks = receipts
    result = verified_inventory_bridge(data, context, catalog, read_from(blocks))
    assert "50 百万" in result["answer"] and "25.00%" in result["answer"]
    assert "+10" in result["answer"] and "-40" in result["answer"]
    assert [x["value"] for x in result["arithmetic_audit"]["results"]] == [
        "50",
        "200",
        "25.00",
        "150",
    ]
    assert "[E10]" in result["answer"] and "[E62]" in result["answer"]
    data["inputs"]["original_question"] = "那其余部分都归因于需求改善，可以吗？"
    context.latest_focus.metric = "存货减值影响"
    result = verified_inventory_bridge(data, context, catalog, read_from(blocks))
    assert result["answer"].startswith("不能把剩余的 **150 百万")
    assert "平均售价上升和制造成本下降" in result["answer"] and "[E11]" in result["answer"]


@pytest.mark.parametrize(
    "change", ["wrong_scope", "missing_mdna_units", "unit_mismatch", "bad_net", "rate"]
)
def test_inventory_bridge_falls_back_without_verified_operands(receipts, change):
    data, context, catalog, blocks = receipts
    if change == "wrong_scope":
        data["conversation_resolution"]["intent"]["business_scope"] = "产品收入"
    elif change == "missing_mdna_units":
        del data["runtime_evidence"][0]
    elif change == "rate":
        context.latest_focus.metric = "毛利率"
    else:
        key, before, after = (
            ("10", "millions", "thousands")
            if change == "unit_mismatch"
            else ("13", "10 | $ | (40)", "10 | $ | (30)")
        )
        b = blocks[key]
        text = b.text.replace(before, after)
        blocks[key] = b.model_copy(update={"text": text, "end": b.start + len(text)})
        evidence = next(x for x in data["runtime_evidence"] if x["citation"] == f"E{key}")
        evidence["text"] = text
        evidence["source_spans"][0]["end"] = b.start + len(text)
    assert verified_inventory_bridge(data, context, catalog, read_from(blocks)) is None
