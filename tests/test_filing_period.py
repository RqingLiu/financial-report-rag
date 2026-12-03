from datetime import date
from types import SimpleNamespace

import pytest
from test_planning import filing

from finrag.agent.conversation import prepare_research_turn
from finrag.agent.filing_period import contains_period_end, in_scope_filings, period_question
from finrag.agent.planner import Catalog, Request
from finrag.agent.state import Conversation, TurnResult
from finrag.evaluation.conversation_live import execute_with_presentation, new_turn
from finrag.serving.config import ServingConfig


@pytest.mark.parametrize("text, expected", [
    ("请核对 FY25 年报是哪天结束的。", True),
    ("这份财报的财年结束日是哪天？", True),
    ("When did that fiscal year end?", True),
    ("FY25 年报是哪天公布的？", False),
    ("这份报告期哪天结束，然后给我营业利润。", False),
    ("截止日再拨早一天，这份年报还算数吗？", False),
])
def test_isolated_fiscal_period_end_recognition(text, expected):
    assert period_question(text) == expected


def test_report_year_cutoff_and_known_company_scope():
    original = filing("NOVA", 2025, "2026-01-30")
    amended = original.model_copy(update={"id": "amended", "form": "10-K/A", "filed_at": "2026-02-10"})
    other = filing("OTHER", 2025, "2026-01-30")
    context = SimpleNamespace(prior_report_ids=[original.id, amended.id], comparison_status="inactive", pending_clarification=None)
    catalog = Catalog([original, amended, other])
    request = Request(question="FY25 年报是哪天结束？", as_of="2026-02-01")
    assert in_scope_filings(request, context, catalog) == [original]
    assert not in_scope_filings(request.model_copy(update={"question": "FY24 年报是哪天结束？"}), context, catalog)
    context.prior_report_ids.append(other.id)
    assert not in_scope_filings(request, context, catalog)
    selected = request.model_copy(update={"confirmed_context": {"report_document_id": original.id}})
    assert in_scope_filings(selected, context, catalog) == [original]
    context.prior_report_ids = [original.id, amended.id]
    conflict = amended.model_copy(update={"filed_at": "2026-01-30", "period_end": "2025-01-27"})
    assert not in_scope_filings(request, context, Catalog([original, conflict]))


def test_reused_period_citation_does_not_pick_a_comparative_or_filing_date():
    end = date(2025, 12, 31)
    assert contains_period_end("For the fiscal year ended December 31, 2025", end)
    assert contains_period_end("Year ended\n| December 29, 2024 | December 31, 2025", end)
    assert not contains_period_end("Year ended\n| December 31, 2025 | December 31, 2026", end)
    assert not contains_period_end("Filed on December 31, 2025", end)


def test_catalog_metadata_answer_uses_real_report_without_a_provider():
    c = Conversation(id="c", owner_id="owner", default_as_of="2026-02-01", created_at="test")
    doc = filing("NOVA", 2025, "2026-01-31")
    previous = new_turn(c, 1, {"turn_id": "previous", "message": "Can I use that filing?"})
    previous.status = "completed"
    previous.result = TurnResult(outcome="answered", answer="Yes", report_document_ids=[doc.id])
    current = new_turn(c, 2, {"turn_id": "date", "message": "这份财报的财年结束日是哪天？"})
    prepared = prepare_research_turn(c, current, [previous], presentation_reuse=True)
    trace = execute_with_presentation(prepared, current, ServingConfig(presentation_reuse=True),
                                      SimpleNamespace(catalog=lambda: Catalog([doc])), None, None)
    record = TurnResult.model_validate(trace["presentation_run_receipt"])
    assert record.report_document_ids == [doc.id] and record.resolved_intent.fact_years == [2025]
    assert doc.source_url in record.answer and doc.period_end in record.answer
    assert trace["metadata_response"]["period_end"] != trace["metadata_response"]["filed_at"]
