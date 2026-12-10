from decimal import Decimal

import pytest

from finrag.agent.comparison_reuse import (
    baseline_request,
    comparison_request,
    is_restatement_note,
    operating_row,
)
from finrag.agent.state import SavedComparison

TABLE = (
    "| Year Ended\n | December 31, 2024 | December 31, 2025\n(In millions)\n"
    "Operating income (loss): | |\nUnrelated | $ | 900 | $ | 999\nLogistics and Services | 120 | 146"
)
NOTE = "We combined the Logistics and Services segments. All prior period segment data were retrospectively adjusted."
PARTS = ("Logistics", "Services")


@pytest.mark.parametrize(
    "text, valid",
    [
        ("这两块合起来赚多少，先用 FY24 重述后的数做基准。", True),
        ("这两块合起来赚多少，先用 FY24 原报表的数做基准。", False),
        ("这两块合起来赚多少，先用 FY24 重述后的数做基准，然后换一个公司。", False),
        ("这两块合计净利润，先用 FY24 重述后的数做基准。", False),
        ("How much did those two segments earn combined, use restated FY2024 as the baseline.", True),
    ],
)
def test_baseline_activation_requires_a_literal_explicit_restatement_definition(text, valid):
    assert bool(baseline_request(text)) == valid


def test_comparison_operands_are_same_named_group_and_same_consecutive_annual_columns():
    assert is_restatement_note(NOTE, PARTS)
    assert not is_restatement_note(NOTE, ("Other", "Services"))
    values = operating_row(TABLE, "2025-12-31", PARTS)
    assert values[:2] == (Decimal(146), Decimal(120))
    assert operating_row(TABLE, "2025-12-30", PARTS) is None
    assert operating_row(TABLE.replace("2024", "2023"), "2025-12-31", PARTS) is None
    assert (
        operating_row(
            TABLE + "\nNet income: | |\nLogistics and Services | 30 | 50", "2025-12-31", PARTS
        )
        is None
    )
    assert not comparison_request("比之前的基准高多少，以及预测明年收入？")


def test_saved_baseline_pin_serializes_only_source_identity_and_coordinates():
    data = {
        "basis": {
            "ticker": "GENERIC",
            "metric": "分部经营利润",
            "business_scope": "Logistics + Services",
            "base_fiscal_year": 2024,
            "presentation": "restated",
            "source_document_id": "report",
        },
        "confirmed_in_turn_id": "older-turn",
        "source_pin": {
            "document_id": "report",
            "document_hash": "a" * 64,
            "publication_id": "pin",
            "chunk_id": "segment-table",
            "spans": [{"block_id": "b1", "start": 100, "end": 300}],
        },
    }
    carried = SavedComparison.model_validate(data)
    assert SavedComparison.model_validate_json(carried.model_dump_json()) == carried
    assert "value" not in carried.model_dump()["source_pin"]


def test_temporary_group_amount_and_restatement_comparison_leave_baseline_unset():
    from types import SimpleNamespace

    from test_planning import filing

    from finrag.agent.comparison_reuse import (
        TEMPORARY_AMOUNT,
        TEMPORARY_CHANGE,
        comparable_answer,
        temporary_group_request,
    )
    from finrag.agent.conversation_planning import ConversationPlanningContext
    from finrag.agent.planner import Catalog, Request
    from finrag.agent.state import TurnResult
    from finrag.core.models import Block

    doc = filing("NOVA", 2025, "2026-02-10").model_copy(
        update={
            "period_end": "2025-12-31",
            "sha256": "e" * 64,
        }
    )
    blocks = {
        name: Block(
            id=name,
            document_id=doc.id,
            ordinal=index,
            section="Item 8",
            kind=kind,
            text=text,
            start=index * 1000,
            end=index * 1000 + len(text),
            locator={},
        )
        for index, (name, kind, text) in enumerate(
            [("note", "text", NOTE), ("table", "table", TABLE)], 1
        )
    }
    store = SimpleNamespace(
        catalog=lambda: Catalog([doc]),
        publication=lambda _: {"signature": "signed"},
        block_payloads=lambda ids: [{"payload": blocks[i].model_dump()} for i in ids],
        restatement_notes=lambda _: [{"payload": blocks["note"].model_dump()}],
    )
    initial_question = "List the Logistics and Services segment revenue individually."
    initial = TurnResult(
        outcome="answered",
        answer="Separate revenues [E4].",
        report_document_ids=[doc.id],
        resolved_intent={
            "question": initial_question,
            "tickers": ["NOVA"],
            "fact_years": [2025],
            "business_scope": "Logistics and Services two operating segments, reported separately",
            "metric": "收入",
        },
        presentation={
            "as_of": "2026-05-01",
            "statements": ["Separate revenues [E4]."],
            "citations": {
                "E4": {
                    "document_id": doc.id,
                    "document_hash": doc.sha256,
                    "publication_id": "signed",
                    "chunk_id": "original",
                    "spans": [
                        {
                            "block_id": "table",
                            "start": blocks["table"].start,
                            "end": blocks["table"].end,
                        }
                    ],
                }
            },
        },
    )
    aggregate = "Show the combined operating income for those two businesses."
    current = SimpleNamespace(
        request=Request(question=aggregate, as_of="2026-05-01"),
        presentation_prior=SimpleNamespace(id="original", result=initial),
        planning_context=ConversationPlanningContext(
            latest_focus=initial.resolved_intent,
            latest_focus_turn_id="original",
            prior_report_ids=[doc.id],
            recent_users=[{"turn_id": "original", "question": initial_question}],
        ),
    )
    assert not comparable_answer(current, store)
    first, _, _ = comparable_answer(current, store, temporary_reuse=True)
    assert first.reason == TEMPORARY_AMOUNT and "146 百万" in first.answer
    assert first.comparison_definition is None
    assert not temporary_group_request("跟上一年按相同口径差多少？顺便预测明年。")
    current.request = Request(question="跟上一年按相同口径差多少？", as_of="2026-05-01")
    current.presentation_prior = SimpleNamespace(id="group", result=first)
    current.planning_context.latest_focus = first.resolved_intent
    current.planning_context.latest_focus_turn_id = "group"
    second, _, _ = comparable_answer(current, store, temporary_reuse=True)
    assert second.reason == TEMPORARY_CHANGE and "26 百万" in second.answer
    assert second.comparison_definition is None
    assert second.resolved_intent.comparison_source_turn_id is None
