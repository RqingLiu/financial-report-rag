"""Provider-free guards for generic disclosure and history cases."""

from datetime import date

import pytest
from test_agent_graph import setup_receipts
from test_planning import filing

from finrag.agent.conversation_cutoff import is_filing_eligibility, resolve_cutoff
from finrag.agent.conversation_planning import ConversationPlanningContext, observed_report_ids
from finrag.agent.planner import Catalog, Request
from finrag.agent.runner import execute
from finrag.evaluation.benchmark import response_text
from finrag.serving.config import ServingConfig


@pytest.mark.parametrize(
    ("question", "expected", "reason"),
    [
        ("披露截止日提前两天，这份报告还能用吗？", "2024-02-28", "relative_days"),
        ("Move the disclosure cutoff 2 days later.", "2024-03-03", "relative_days"),
        ("将信息截止日改为 2024/02/29", "2024-02-29", "explicit_date"),
        ("把资料截至日移到 2024 年 2 月 29 日，再查现金流", "2024-02-29", "explicit_date"),
        ("以 2024年2月29日 为信息截止日，这份年报可用吗？", "2024-02-29", "explicit_date"),
        ("只使用截至 2024/02/29 所公开的资料，查营业收入", "2024-02-29", "explicit_date"),
        ("信息范围改回截至 2024-02-29，查现金流", "2024-02-29", "explicit_date"),
        ("Only consider filings published by 2024-02-29.", "2024-02-29", "explicit_date"),
        ("截至 2023 年 12 月 31 日的现金余额", "2024-03-01", "conversation_default"),
        ("财年截止日 2023 年 12 月 31 日的收入", "2024-03-01", "conversation_default"),
        ("财年截至日 2023 年 12 月 31 日的收入", "2024-03-01", "conversation_default"),
        ("截止日推迟几天", "2024-03-01", "unresolved_cutoff_change"),
        ("不要把信息截止日推迟两天", "2024-03-01", "negated_cutoff_change"),
        ("披露截止日改为 2024-02-30", "2024-03-01", "invalid_cutoff_date"),
    ],
)
def test_turn_cutoff_language(question, expected, reason):
    r = resolve_cutoff(question, date(2024, 3, 1))
    assert r.effective.isoformat() == expected
    assert r.reason == reason


def test_prior_cutoff_requires_a_recorded_turn_and_cannot_override_an_explicit_ui_date():
    session_date = date(2025, 4, 1)
    historical = date(2025, 2, 3)
    text = "沿用上轮的披露截止日。这份年报可用吗？"
    assert resolve_cutoff(text, session_date).needs_clarification
    reused = resolve_cutoff(text, session_date, previous_turn=(historical, "previous-turn"))
    assert reused.effective == historical
    assert reused.trace()["source_turn_id"] == "previous-turn"
    conflict = resolve_cutoff(
        text, session_date, locked=True, previous_turn=(historical, "previous-turn")
    )
    assert conflict.needs_clarification and conflict.effective == session_date
    assert is_filing_eligibility(text)


@pytest.mark.parametrize(
    "question",
    [
        "截止日提前一天，这份年报还算数吗？",
        "Is that annual report still eligible?",
        "这份报告可用吗？",
        "以 2024年2月29日 为信息截止日，这份年报可用吗？",
    ],
)
def test_eligibility_route_only_for_sole_request(question):
    assert is_filing_eligibility(question)
    assert not is_filing_eligibility(question + " 然后告诉我当期营收。")
    assert not is_filing_eligibility("截止日提前一天并且分析利润，这份年报还算数吗？")


class NoCalls:
    def generate(self, *args, **kwargs):
        raise AssertionError("Metadata and known clarification must stay local")


def test_reports_filed_after_cutoff_are_answered_from_metadata(monkeypatch, tmp_path):
    _, store, _ = setup_receipts(monkeypatch, tmp_path)
    f = filing("ORBIT", 2024, "2025-03-01")
    store.catalog = lambda: Catalog([f])
    request = Request(question="披露截止日提前一天，这份报告还能用吗？", as_of="2025-03-01")
    data = execute(
        request,
        ServingConfig(),
        store,
        NoCalls(),
        None,
        conversation_planning=ConversationPlanningContext(prior_report_ids=[f.id]),
    )
    assert data["agent"]["outcome"] == "answered"
    assert data["metadata_response"]["eligible"] is False
    assert observed_report_ids(data) == [f.id]
    assert data["inputs"]["as_of"] == "2025-02-28"
    assert data["runtime_evidence"] == []
    assert data["agent"]["usage"]["sql_attempts"] == 0
    assert "2025-03-01" in response_text(data)
    catalog = next(s for s in data["stages"] if s["name"] == "catalog_snapshot")
    assert catalog["outputs"]["catalog"][0]["reports"] == []


def test_conflicting_explicit_cutoff_clarifies_instead_of_search(monkeypatch, tmp_path):
    _, store, _ = setup_receipts(monkeypatch, tmp_path)
    request = Request(question="截止日再往前一天，查现金流。", as_of="2026-11-08")
    data = execute(
        request,
        ServingConfig(),
        store,
        NoCalls(),
        None,
        conversation_planning=ConversationPlanningContext(cutoff_locked=True),
    )
    assert data["agent"]["outcome"] == "clarification_required"
    assert data["conversation_cutoff"]["reason"] == "conflicting_current_cutoff"
    assert not data.get("search_records")


def test_prior_filing_must_match_confirmed_report_year(monkeypatch, tmp_path):
    _, store, _ = setup_receipts(monkeypatch, tmp_path)
    f = filing("ORBIT", 2024, "2025-03-01")
    store.catalog = lambda: Catalog([f])
    data = execute(
        Request(
            question="这份报告可用吗？",
            as_of="2026-01-03",
            confirmed_context={"companies": [{"ticker": "ORBIT", "report_years": [2025]}]},
        ),
        ServingConfig(),
        store,
        NoCalls(),
        None,
        conversation_planning=ConversationPlanningContext(prior_report_ids=[f.id]),
    )
    assert data["agent"]["outcome"] == "clarification_required"
    assert not data.get("metadata_response")
    assert not data.get("search_records")


@pytest.mark.parametrize(("query", "expected"), [
    ("只看 2025 年 5 月 10 日及以前披露的资料", "2025-05-10"),
    ("只看 2025 年 5 月 10 日之前公开的材料", "2025-05-09"),
    ("Use filings published before March 1, 2024", "2024-02-29"),
    ("Only use documents available on or before March 1, 2024", "2024-03-01"),
    ("2025年5月10日的存货金额", "2026-05-01"),
])
def test_publication_boundary_and_fact_date(query, expected):
    from datetime import date

    from finrag.agent.conversation_cutoff import resolve_cutoff

    assert resolve_cutoff(query, date(2026, 5, 1)).effective.isoformat() == expected
