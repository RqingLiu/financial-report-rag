import pytest
from test_planning import filing

from finrag.agent.conversation_planning import (
    ConversationPlanningContext,
    PriorUserTurn,
    plan_conversation_request,
)
from finrag.agent.planner import Catalog, PipelineConfig, Request
from finrag.agent.segment_followup import prior_operating_margin, propose_segment_margin
from finrag.agent.state import ResolvedIntent


def setup():
    doc = filing("NOVA", 2025, "2026-02-04")
    question = "NCS FY2025 revenue compared with FY2024?"
    context = ConversationPlanningContext(
        recent_users=[PriorUserTurn(turn_id="revenue", question=question)],
        latest_focus=ResolvedIntent(
            question=question,
            tickers=["NOVA"],
            fact_years=[2025, 2024],
            metric="NCS net sales",
            business_scope="NCS segment",
        ),
        latest_focus_turn_id="revenue",
        prior_report_ids=[doc.id],
    )
    return Catalog(
        [doc], segment_labels={doc.id: {"NCS": "nova:NetworkCloudServicesMember"}}
    ), context


def test_margin_followup_preserves_segment_and_scope_in_normal_planner(tmp_path):
    catalog, context = setup()
    request = Request(question="And did the margin rise as well?", as_of="2026-03-01")
    resolved, event = plan_conversation_request(
        request, context, catalog, PipelineConfig(), None, tmp_path
    )
    scope = resolved.research.companies[0]
    assert scope.ticker == "NOVA" and scope.source_mention == "NCS"
    assert scope.report_years == [2025] and resolved.intent.fact_years == [2025, 2024]
    assert resolved.intent.history_source_turn_ids == ["revenue"]
    assert resolved.intent.formula is None
    assert event["source"] == "segment_margin_followup" and event["model_called"] is False


@pytest.mark.parametrize(
    ("question", "update"),
    [
        ("利润率也跟着涨了吗？", {"metric": "毛利润 / 收入"}),
        ("利润率也跟着涨了吗？", {"fact_years": [2025, 2023]}),
        ("利润率也跟着涨了吗？", {"tickers": ["NOVA", "OTHER"]}),
        ("母公司整体利润率也跟着涨了吗？", {}),
        ("2023 毛利率也跟着涨了吗？", {}),
        ("Did the margin rise for a different business?", {}),
    ],
)
def test_margin_followup_does_not_switch_measure_issuer_or_year(question, update):
    catalog, context = setup()
    context.latest_focus = context.latest_focus.model_copy(update=update)
    assert not propose_segment_margin(
        Request(question=question, as_of="2026-03-01"), context, catalog
    )


def test_margin_followup_requires_one_eligible_unambiguous_business():
    catalog, context = setup()
    question = "利润率也跟着涨了吗？"
    assert not propose_segment_margin(
        Request(question=question, as_of="2026-01-01"), context, catalog
    )
    ambiguous = Catalog(
        [*catalog.filings, filing("OTHER", 2025, "2026-01-01")],
        segment_labels={catalog.filings[0].id: {"NCS"}, "OTHER_FY2025": {"NCS"}},
    )
    current = Request(question=question, as_of="2026-03-01")
    assert not propose_segment_margin(current, context, ambiguous)
    context.latest_focus_turn_id = "not-the-latest-turn"
    assert not propose_segment_margin(current, context, catalog)


@pytest.mark.parametrize(
    ("previous", "accepted"),
    [
        ("NCS FY2025 revenue and operating income?", True),
        ("NCS FY2025 revenue?", False),
        ("NCS FY2025 revenue and operating income, versus gross profit?", False),
    ],
)
def test_prior_margin_requires_reported_revenue_and_operating_income(previous, accepted):
    catalog, context = setup()
    context.recent_users[0].question = previous
    context.latest_focus.fact_years = [2025]
    context.latest_focus.metric = "revenue and operating income"
    request = Request(question="How much did the margin change year over year?", as_of="2026-03-01")
    bound = prior_operating_margin(request, context, catalog)
    assert bool(bound) == accepted
    if bound:
        name, intent = bound
        assert name == "NCS" and intent.fact_years == [2025, 2024]
        assert intent.history_source_turn_ids == ["revenue"]


@pytest.mark.parametrize(
    ("question", "scope", "accepted"),
    [
        ("网络服务 2025 的收入和经营利润", "网络服务（NCS）分部", True),
        ("芯片服务 2025 的收入和经营利润", "网络服务（NCS）分部", False),
        ("母公司 2025 的收入和经营利润", "母公司（NCS）分部", False),
        ("不包括 网络服务 2025 的收入和经营利润", "网络服务（NCS）分部", False),
    ],
)
def test_translated_segment_must_be_literal_and_distinct_from_legal_issuer(question, scope, accepted):
    _, context = setup()
    doc = filing("NOVA", 2025, "2026-02-04")
    catalog = Catalog([doc], [{"ticker": "NOVA", "name": "母公司"}], segment_labels={doc.id: {"NCS"}})
    context.recent_users[0].question = question
    context.latest_focus.fact_years = [2025]
    context.latest_focus.metric = "收入与经营利润"
    context.latest_focus.business_scope = scope
    result = prior_operating_margin(
        Request(question="与上年相比，经营利润率变化了多少？", as_of="2026-03-01"), context, catalog,
    )
    assert bool(result) == accepted


@pytest.mark.parametrize(
    ("previous", "statements", "accepted"),
    [
        ("网络服务 2025 收入和经营利润是多少？", ("NCS revenue[E1]", "NCS operating income[E1]"), True),
        ("NOVA 2025 收入和经营利润是多少？", ("NCS revenue[E1]", "NCS operating income[E1]"), False),
        ("不包括 网络服务 2025 收入和经营利润", ("NCS revenue[E1]", "NCS operating income[E1]"), False),
        ("网络服务 2025 收入和经营利润是多少？", ("NCS revenue[E1]", "Operating income[E2]"), False),
        ("网络服务 2025 收入和经营利润是多少？", ("NCS revenue[E1]", "Workflows operating income[E2]"), False),
    ],
)
def test_localized_scope_requires_both_cited_operands_for_one_published_segment(previous, statements, accepted):
    catalog, context = setup()
    catalog = Catalog(catalog.filings, segment_labels={catalog.filings[0].id: {"NCS", "Workflows"}})
    context.recent_users[0].question = previous
    context.latest_focus.fact_years = [2025]
    context.latest_focus.metric = "收入与经营利润"
    context.latest_focus.business_scope = "网络服务"
    binding = prior_operating_margin(
        Request(question="与上年相比，经营利润率变化了多少？", as_of="2026-03-01"), context, catalog, statements,
    )
    assert bool(binding) == accepted
    if binding:
        assert binding[0] == "NCS"


@pytest.mark.parametrize("fault", ["none", "amount", "label", "year", "issuer", "duplicate", "missing_ref", "legal"])
def test_translated_focus_requires_a_unique_cited_pair(fault):
    catalog, context = setup()
    doc = catalog.filings[0]
    catalog = Catalog([doc], segment_labels={doc.id: {"NCS", "Cloud Suite"}})
    context.latest_focus.fact_years = [2025]
    context.latest_focus.metric = "Revenue and operating income"
    context.latest_focus.business_scope = "NCS" if fault != "label" else "Cloud Suite"
    subject = "NOVA" if fault == "legal" else "网络服务"
    context.recent_users[0].question = f"{subject} 2025 收入和经营利润"
    sales = 560 if fault == "duplicate" else 330
    text = (
        "| Year Ended December 31,\n | 2024 | 2025\nRevenues: | |\nNCS | 440 | 560\n"
        f"Cloud Suite | 300 | {sales}\nOperating income (loss): | |\n"
        "NCS | 23 | 81\nCloud Suite | 35 | 81"
    )
    statements = [f"{subject} 2025 收入 560，经营利润 {82 if fault == 'amount' else 81} [E1]。"]
    evidence = {"E2" if fault == "missing_ref" else "E1": {
        "text": text, "ticker": "OTHER" if fault == "issuer" else "NOVA",
        "fiscal_year": 2024 if fault == "year" else 2025,
    }}
    result = prior_operating_margin(
        Request(question="与上年相比，经营利润率变化了多少？", as_of="2026-03-01"), context, catalog,
        statements, evidence=evidence,
    )
    assert bool(result) == (fault == "none")
