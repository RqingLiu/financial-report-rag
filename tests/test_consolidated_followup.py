from types import SimpleNamespace

import pytest
from test_planning import filing

from finrag.agent.consolidated_followup import AMOUNT_REASON, SCALE_REASON, statement_request
from finrag.agent.conversation import prepare_research_turn
from finrag.agent.planner import Catalog
from finrag.agent.state import Conversation, TurnResult
from finrag.core.models import Block
from finrag.evaluation.conversation_live import execute_with_presentation, new_turn
from finrag.serving.config import ServingConfig


def test_switch_to_published_statement_then_reuse_and_rescale():
    doc = filing("NOVA", 2025, "2026-03-03").model_copy(
        update={"period_end": "2025-12-31", "sha256": "d" * 64}
    )
    original = "Business segment evidence"
    title = "Consolidated Statements of Income"
    units = "(In millions of U.S. dollars)"
    table = (
        "For the year ended | Dec 31, 2025 | Dec 31, 2024\n"
        "Net sales | $ | 1250 | $ | 925\nOperating income | 125 | 98"
    )
    blocks = [
        Block(
            id=str(i),
            document_id=doc.id,
            ordinal=i,
            kind=kind,
            section="Item 8",
            text=text,
            start=i * 1000,
            end=i * 1000 + len(text),
            locator={},
        )
        for i, (kind, text) in enumerate(
            [("text", original), ("heading", title), ("text", units), ("table", table)]
        )
    ]
    by_id = {b.id: {"payload": b.model_dump()} for b in blocks}
    lookups = []

    def read_statement(document, titles):
        lookups.append(document)
        assert document == doc.id and title.casefold() in titles
        return [by_id[str(i)] for i in (1, 2, 3)]

    store = SimpleNamespace(
        catalog=lambda: Catalog([doc]),
        publication=lambda _: {"signature": "pin"},
        source_statement_blocks=read_statement,
        block_payloads=lambda ids: [by_id[identifier] for identifier in ids],
    )
    c = Conversation(id="test", owner_id="owner", default_as_of="2026-08-01", created_at="test")
    previous = new_turn(c, 1, {"turn_id": "previous", "message": "比较上年和本年的业务收入。"})
    previous.status = "completed"
    previous.result = TurnResult(
        outcome="answered",
        answer="已取到分部收入[E7]。",
        report_document_ids=[doc.id],
        resolved_intent={
            "question": "比较上年和本年的业务收入。",
            "tickers": [doc.ticker],
            "fact_years": [2024, 2025],
            "metric": "营收",
            "business_scope": "Commercial",
        },
        presentation={
            "as_of": c.default_as_of,
            "statements": ["已取到分部收入[E7]。"],
            "citations": {
                "E7": {
                    "document_id": doc.id,
                    "document_hash": doc.sha256,
                    "publication_id": "pin",
                    "chunk_id": "existing",
                    "spans": [
                        {
                            "block_id": blocks[0].id,
                            "start": blocks[0].start,
                            "end": blocks[0].end,
                        }
                    ],
                }
            },
        },
    )
    config = ServingConfig(presentation_reuse=True, verified_consolidated_followup=True)
    history = [previous]
    for idx, (message, reason, number) in enumerate(
        [
            ("公司合并总收入写一行。只看 FY25。", AMOUNT_REASON, "1,250 百万美元"),
            ("再换算成十亿美元？", SCALE_REASON, "1.25 十亿美元"),
            ("FY25 合并经营利润多少？", AMOUNT_REASON, "125 百万美元"),
        ],
        2,
    ):
        turn = new_turn(c, idx, {"turn_id": f"followup{idx}", "message": message})
        prepared = prepare_research_turn(c, turn, history, presentation_reuse=True)
        trace = execute_with_presentation(prepared, turn, config, store, None, None)
        result = TurnResult.model_validate(trace["presentation_run_receipt"])
        assert result.reason == reason and number in result.answer
        assert result.resolved_intent.business_scope == "公司合并"
        assert not trace["generation"]["model_called"]
        pin = result.presentation.citations["E1"]
        assert pin.chunk_id == blocks[3].id and len(pin.spans) == 3
        assert result.resolved_intent.fact_years == [2025]
        history.append(turn.model_copy(update={"status": "completed", "result": result}))
    assert lookups == [doc.id]


@pytest.mark.parametrize(
    "text",
    [
        "FY25 合并经营利润是多少，再算分部利润率？",
        "把上面的金额换成人民币？",
        "如果换成十亿欧元？",
    ],
)
def test_currency_exchange_and_compound_requests_are_not_statement_shortcuts(text):
    assert statement_request(text) is None
