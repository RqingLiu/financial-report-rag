from types import SimpleNamespace

import pytest
from test_planning import filing

from finrag.agent.cash_flow_followup import APPROVAL_VERSION, PARTIAL_VERSION, VERSION, flow_request
from finrag.agent.conversation import prepare_research_turn
from finrag.agent.planner import Catalog, Request
from finrag.agent.state import Conversation, TurnResult
from finrag.answering.cash_flow import cash_flow_rows
from finrag.core.models import Block
from finrag.evaluation.conversation_live import execute_with_presentation, new_turn
from finrag.serving.config import ServingConfig

STRICT = """| Year Ended
| December 31, 2025 | December 31, 2024
| (In millions of U.S. dollars)
Cash flows from operating activities:
Net cash provided by operating activities of continuing operations | 110 | 100
Net cash provided by operating activities of discontinued operations | 40 | —
Net cash provided by operating activities | 150 | 100
Cash flows from investing activities:
Purchases of property, plant and equipment | (20) | (18)
Acquisitions | (60) | —
Net cash used in investing activities of continuing operations | (80) | (18)
Purchases of property and equipment | (9) | —
Net cash used in investing activities of discontinued operations | (9) | —
Net cash used in investing activities | (89) | (18)
Cash flows from financing activities:
Principal payments on property and equipment and intangible assets | (7) | (8)
"""

MIXED = """| Year Ended
| December 31, 2026 | December 31, 2025
Cash flows from operating activities:
Net cash provided by operating activities | 350 | 300
Cash flows from investing activities:
Purchases related to property and equipment and intangible assets | (75) | (69)
Purchases of marketable securities | (820) | (760)
Net cash used in investing activities | (895) | (829)
Cash flows from financing activities:
Principal payments on property and equipment and intangible assets | (10) | (8)
"""


@pytest.fixture
def statements():
    north = filing("NORTH", 2025, "2026-03-01").model_copy(
        update={"period_end": "2025-12-31", "sha256": "a" * 64}
    )
    south = filing("SOUTH", 2026, "2027-03-01").model_copy(
        update={"period_end": "2026-12-31", "sha256": "b" * 64}
    )
    blocks = {}
    title = "Consolidated Statements of Cash Flows"
    for doc, body, separate_unit in ((north, STRICT, None), (south, MIXED, "(In millions of U.S. dollars)")):
        texts = [("text", title)]
        if separate_unit:
            texts.append(("text", separate_unit))
        texts.append(("table", body.strip()))
        blocks[doc.id] = [
            Block(id=f"{doc.id}-{i}", document_id=doc.id, ordinal=i, kind=kind, section="Item 8",
                  text=text, start=i*500, end=i*500+len(text), locator={})
            for i, (kind, text) in enumerate(texts)
        ]
    payloads = {b.id: {"payload": b.model_dump()} for group in blocks.values() for b in group}
    lookups = []

    def read(document, titles):
        if document not in blocks or title.casefold() not in titles:
            return []
        lookups.append(document)
        return [payloads[b.id] for b in blocks[document]]

    store = SimpleNamespace(
        catalog=lambda: Catalog([north, south]), publication=lambda _: {"signature": "verified"},
        source_statement_blocks=read, block_payloads=lambda ids: [payloads[k] for k in ids],
    )
    return north, south, store, lookups


def test_strict_formula_missing_combined_operand_then_per_row_consent(statements):
    north, south, store, lookups = statements
    conversation = Conversation(id="test", owner_id="owner", default_as_of="2027-04-01", created_at="test")
    config = ServingConfig(verified_cash_flow_basis=True, presentation_reuse=True)
    requests = (
        ("Calculate NORTH FY2025 free cash flow. Use total operating cash flow minus cash purchases "
         "of property, plant and equipment, including discontinued operations."),
        "Add a row for SOUTH FY2026 using the same formula.",
        "SOUTH can use the combined spending and label it separately.",
    )
    history = []
    for i, (question, expected, version) in enumerate(zip(
        requests, ("answered", "partial_answer", "answered"), (VERSION, PARTIAL_VERSION, APPROVAL_VERSION), strict=True,
    ), 1):
        turn = new_turn(conversation, i, {"turn_id": f"t{i}", "message": question})
        pending = prepare_research_turn(conversation, turn, history, presentation_reuse=True)
        trace = execute_with_presentation(pending, turn, config, store, None, None)
        result = TurnResult.model_validate(trace["presentation_run_receipt"])
        assert result.outcome == expected and result.prompt_id == version
        receipts = trace["generation"]["arithmetic_audit"]["rows"]
        assert receipts[0]["value"] == "121" and receipts[0]["cash_purchases"] == ["20", "9"]
        assert not receipts[0]["combined_authorized"] and not trace["generation"]["model_called"]
        if i == 2:
            assert receipts[1]["value"] is None and "275" not in result.answer
            assert result.presentation is not None
            assert result.citation_map["E1"]["source_turn_id"] == "t1"
            assert "source_turn_id" not in result.citation_map["E2"]
        if i == 3:
            assert receipts[1]["value"] == "275" and receipts[1]["combined_authorized"]
            assert result.source_turn_ids == ["t2"]
            assert {ref["source_turn_id"] for ref in result.citation_map.values()} == {"t2"}
        history.append(turn.model_copy(update={"status": "completed", "result": result}))
    assert lookups == [north.id, south.id]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("| 150 | 100", "| 149 | 100"),
        ("| (89) | (18)", "| (96) | (18)"),
        ("| (9) | —", "| 9 | —"),
        ("Purchases of property and equipment |", "Purchases of intangible assets |"),
        ("December 31, 2025", "June 30, 2025"),
    ],
)
def test_cash_flow_declines_unverified_basis_sign_or_date(old, new):
    assert cash_flow_rows(STRICT.strip().replace(old, new), "2025-12-31") is None


def test_approval_requires_explicit_row_consent():
    assert flow_request("SOUTH reports combined spending and labels it separately, right?") is None
    assert flow_request("给 NORTH 和 SOUTH 都一起改成合并支出？") is None
    assert flow_request("那 SOUTH 可以用合并支出，单独标注就行。") == ("approve", "SOUTH", None, False)


def test_confirmed_filing_scope_and_amended_cash_flow_guard(statements):
    from finrag.agent.cash_flow_followup import eligible_filing

    north, south, store, _ = statements
    amended = north.model_copy(update={
        "id": "amended", "form": "10-K/A", "amends_document_id": north.id, "filed_at": "2026-04-01",
    })
    store.source_amendment_notes = lambda _: []
    catalog = Catalog([north, south, amended])
    cutoff = Request(question="cash flow", as_of="2026-04-30")
    assert eligible_filing(store, catalog, cutoff, north.ticker, north.fiscal_year) is None
    before = cutoff.model_copy(update={"as_of": "2026-03-15"})
    assert eligible_filing(store, catalog, before, north.ticker, north.fiscal_year) == north
    blocked = before.model_copy(update={"confirmed_context": {"excluded_tickers": [north.ticker]}})
    assert eligible_filing(store, catalog, blocked, north.ticker, north.fiscal_year) is None
