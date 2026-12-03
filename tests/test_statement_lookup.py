from decimal import Decimal
from types import SimpleNamespace

import pytest
from test_planning import filing

from finrag.agent.comparison_memory import comparison_after_turn
from finrag.agent.conversation import prepare_research_turn
from finrag.agent.planner import Catalog, Request
from finrag.agent.state import (
    Conversation,
    PresentationSnapshot,
    ResolvedIntent,
    SavedComparison,
    TurnResult,
)
from finrag.answering.statement_lookup import (
    METRICS,
    lookup_consolidated_line,
    lookup_year,
    render_consolidated_line,
    requested_consolidated_line,
    table_value,
    titled_statement_values,
)
from finrag.core.models import Block
from finrag.evaluation.conversation_live import execute_with_presentation, new_turn
from finrag.serving.config import ServingConfig

METRIC, ROWS = requested_consolidated_line("FY25 合并营业利润多少？")
TABLE = (
    "| Year Ended\n | December 31, 2024 | December 31, 2025\n(In millions)\n"
    "Net revenue | $ | 100 | $ | 200\nOperating income | 10 | (20)\n"
    "Net income | 9 | (22)"
)


@pytest.mark.parametrize("case", ["valid", "wrong_period", "missing_symbol", "metric_collision"])
def test_lookup_follows_the_actual_report_end_column_and_scale(case):
    period, text = "2025-12-31", TABLE
    if case == "wrong_period":
        period = "2025-12-30"
    elif case == "missing_symbol":
        text = text.replace("$ | ", "")
    elif case == "metric_collision":
        text += "\nOperating profit | 15 | 25"
    result = table_value(text, period, ROWS)
    if case == "valid":
        assert result == (Decimal(-20), "百万", False, "Operating income | 10 | (20)")
    else:
        assert result is None


@pytest.mark.parametrize("section_and_net_income", [("Item 8", True), ("Cover", True), ("Cover", False)])
def test_shared_year_end_and_flattened_statement_require_exact_annual_anchors(section_and_net_income):
    section, net_income = section_and_net_income
    doc = filing("NOVA", 2025, "2026-03-03").model_copy(update={"period_end": "2025-12-31"})
    body = (
        "| Year Ended December 31,\n | 2023 |  | 2024 |  | 2025\n"
        "Total net sales | 90 | 100 | 140\nIncome from operations | 12 | 18 | 24"
        + ("\nNet income | $ | 9 | $ | 11 | $ | 30" if net_income else "")
    )
    parts = [Block(
        id=str(i), document_id=doc.id, ordinal=i, kind=kind, section=section,
        text=text, start=1000 * i, end=1000 * i + len(text), locator={},
    ) for i, (kind, text) in enumerate((
        ("heading", "Consolidated Statements of Operations"), ("text", "(in millions)"), ("table", body),
    ))]
    labels = METRICS["总收入"][1]
    matches = list(titled_statement_values(parts, doc, labels))
    if net_income:
        assert len(matches) == 1 and matches[0][1][:3] == (Decimal(140), "百万", False)
    else:
        assert not matches
    shifted = doc.model_copy(update={"period_end": "2025-12-30"})
    assert not list(titled_statement_values(parts, shifted, labels))


@pytest.mark.parametrize("source", ["statement", "segment", "partial", "conflict"])
def test_consolidated_title_and_source_span_are_required(source):
    doc = filing("NOVA", 2025, "2026-03-03").model_copy(update={"period_end": "2025-12-31"})
    raw_title = "Consolidated Statements of Earnings" if source != "segment" else "Segment Results"
    ranges = [("h", raw_title, "text"), ("t", TABLE, "table")]
    if source == "conflict":
        ranges += [("h2", raw_title, "text"), ("t2", TABLE.replace("(20)", "(21)"), "table")]
    blocks = [Block(id=bid, document_id=doc.id, ordinal=i, kind=kind, section="Item 8",
                    text=body, start=i * 1000, end=i * 1000 + len(body), locator={})
              for i, (bid, body, kind) in enumerate(ranges)]
    spans = [{"block_id": b.id, "start": b.start, "end": b.end} for b in blocks]
    if source == "partial":
        spans[1]["end"] -= 1
    evidence = {"E1": {"document_id": doc.id, "source_spans": spans, "text": "\n".join(b.text for b in blocks)}}
    result = lookup_consolidated_line(
        evidence, Catalog([doc]), lambda _: [{"payload": b.model_dump()} for b in blocks],
        ticker="NOVA", year=2025, labels=ROWS,
    )
    if source == "statement":
        rendered = render_consolidated_line(result, METRIC)
        assert "-20 百万（原表以 $ 列示）" in rendered["answer"] and "[E1]" in rendered["answer"]
    else:
        assert result is None


def test_followup_does_not_switch_year_or_accept_a_segment_comparison():
    ctx = SimpleNamespace(
        latest_focus=ResolvedIntent(question="Consolidated revenue?", fact_years=[2025],
                                    tickers=["NOVA"], business_scope="company-wide"),
        pending_clarification=None, comparison_status="inactive",
    )
    assert not requested_consolidated_line("FY25 两个分部合并经营利润多少？")
    assert lookup_year(Request(question="FY25 合并净利润呢？", as_of="2026-05-01"), ctx) == 2025
    assert lookup_year(Request(question="FY24 合并净利润呢？", as_of="2026-05-01"), ctx) is None
    ctx.latest_focus.business_scope = "two named segments"
    assert lookup_year(Request(question="FY25 合并净利润呢？", as_of="2026-05-01"), ctx) is None


def test_reused_company_lookup_keeps_saved_segment_baseline():
    original = filing("NOVA", 2025, "2026-03-03")
    doc = original.model_copy(update={"period_end": "2025-12-31", "sha256": "b" * 64})
    title = "Consolidated Statements of Operations"
    blocks = [
        Block(id="a", document_id=doc.id, ordinal=1, kind="text", section="Item 8",
              text=title, start=0, end=len(title), locator={}),
        Block(id="b", document_id=doc.id, ordinal=2, kind="table", section="Item 8",
              text=TABLE, start=100, end=100 + len(TABLE), locator={}),
    ]
    store = SimpleNamespace(
        catalog=lambda: Catalog([doc]), publication=lambda _: {"signature": "pin"},
        block_payloads=lambda _: [{"payload": b.model_dump()} for b in blocks],
    )
    baseline = SavedComparison(
        basis={"ticker": "NOVA", "metric": "operating income", "business_scope": "two named segments",
               "base_fiscal_year": 2024, "presentation": "restated"}, confirmed_in_turn_id="older",
    )
    c = Conversation(id="c", owner_id="u", default_as_of="2026-05-01", created_at="test",
                     comparison_baseline=baseline)
    previous = new_turn(c, 1, {"turn_id": "p", "message": "Consolidated revenue?"})
    previous.status = "completed"
    previous.result = TurnResult(
        outcome="answered", answer="200[E1]", report_document_ids=[doc.id],
        resolved_intent={"question": "Consolidated revenue?", "fact_years": [2025],
                         "tickers": ["NOVA"], "business_scope": "consolidated"},
        presentation=PresentationSnapshot(
            as_of=c.default_as_of, statements=["200[E1]"], citations={"E1": {
                "document_id": doc.id, "document_hash": doc.sha256, "publication_id": "pin", "chunk_id": "c1",
                "spans": [{"block_id": b.id, "start": b.start, "end": b.end} for b in blocks],
            }},
        ),
    )
    followup = new_turn(c, 2, {"turn_id": "f", "message": "FY25 合并经营利润呢？"})
    prepared = prepare_research_turn(c, followup, [previous], presentation_reuse=True)
    trace = execute_with_presentation(prepared, followup, ServingConfig(presentation_reuse=True), store, None, None)
    result = TurnResult.model_validate(trace["presentation_run_receipt"])
    assert result.route == "reuse_evidence" and result.resolved_intent.fact_years == [2025]
    assert result.source_turn_ids == [previous.id] and result.citation_map["E1"]["document_id"] == doc.id
    assert comparison_after_turn(c.comparison_baseline, followup, result) == baseline
