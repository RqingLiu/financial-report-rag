from datetime import date

import pytest

from finrag.agent.conversation import prepare_research_turn
from finrag.agent.planner import Catalog
from finrag.agent.state import (
    Conversation,
    ConversationTurn,
    PendingClarification,
    TurnInput,
    TurnResult,
)
from finrag.core.models import Filing
from finrag.financial.followup import bind_followup
from finrag.financial.publication_lookup import bind_publication_lookup

NOW = date(2026, 3, 1)


def turn(message, sequence, result=None, clarification_id=None):
    return ConversationTurn(
        id=f"turn-{sequence}", conversation_id="session", sequence=sequence,
        started_at="2026-03-01T00:00:00Z", status="completed" if result else "running",
        input=TurnInput(client_key=f"user-{sequence}", expected_revision=sequence - 1,
                        raw_message=message, clarification_id=clarification_id),
        result=result,
    )


@pytest.fixture
def catalog():
    return Catalog([
        Filing(
            id=f"{ticker}_{fy}", ticker=ticker, cik=index, fiscal_year=fy, form="10-K",
            accession=f"{index}-{fy}", period_end=f"{fy}-12-31", filed_at=f"{fy + 1}-02-26",
            source_url="https://www.sec.gov/example",
        )
        for index, ticker in enumerate(("ORBIT", "POLAR"), 1) for fy in (2024, 2025)
    ])


@pytest.mark.parametrize(("day", "year", "absent"), [(25, 2024, 2025), (26, 2025, None)])
def test_publication_lookup_resolves_only_an_explicit_prior_year_fallback(catalog, day, year, absent):
    cutoff = date(2026, 2, day)
    session = Conversation(id="session", owner_id="owner", created_at="today", default_as_of=cutoff)
    message = "按目前公开的年报，ORBIT FY25 合并营收是多少？若只有上年也请说明。"
    current = turn(message, 1)
    prepared = prepare_research_turn(session, current, [])
    result = bind_publication_lookup(prepared, current, catalog)
    assert result.task.operation == "lookup" and result.task.metric == "revenue"
    assert result.task.targets[0].year == year and result.unavailable_year == absent
    assert result.report_ids == (f"ORBIT_{year}",)

    compound = turn(message + "另外解释利润率为什么涨了。", 1)
    assert bind_publication_lookup(prepare_research_turn(session, compound, []), compound, catalog) is None


@pytest.mark.parametrize(("message", "eligible"), [
    ("把信息截至日改为 2026-02-26，FY25 该指标吗？", True),
    ("把信息截至日改为 2026-02-25，FY25 该指标吗？", False),
    ("把信息截至日改为 2026-02-26，FY24 该指标吗？", False),
    ("把信息截至日改为 2026-02-26，FY25 该指标吗？另外说说风险。", False),
])
def test_publication_lookup_followup_rebinds_prior_metric_and_checks_the_new_cutoff(catalog, message, eligible):
    cutoff = date(2026, 2, 25)
    ask = "ORBIT FY25 合并营收是多少？如果只有前一年请给出。"
    prior = turn(ask, 1, TurnResult(
        outcome="partial_answer", disclosure_as_of=cutoff, report_document_ids=["ORBIT_2024"],
        resolved_intent={"question": ask, "tickers": ["ORBIT"], "fact_years": [2024, 2025],
                         "metric": "revenue", "business_scope": "consolidated"},
    ))
    session = Conversation(id="session", owner_id="owner", created_at="today", default_as_of=cutoff, revision=1)
    current = turn(message, 2)
    prepared = prepare_research_turn(session, current, [prior])
    result = bind_publication_lookup(prepared, current, catalog)
    if eligible:
        assert result.task.targets[0].year == 2025 and result.report_ids == ("ORBIT_2025",)
        assert result.history == (prior.id,) and result.unavailable_year is None
    else:
        assert result is None


@pytest.mark.parametrize(("origin", "reply", "matched"), [
    ("ORBIT 和 POLAR FY25，哪家公司金额更高？", "我指的是合并营收，同一财年。", True),
    ("ORBIT 和 POLAR FY25，哪家更高？", "看合并营收，两家都列出。", True),
    ("ORBIT 和 POLAR FY25，哪家更高？", "看合并营收，还是 FY24。", False),
    ("ORBIT 和 POLAR FY25，哪家更高？", "看合并营收，顺便解释增长原因。", False),
    ("ORBIT 和 POLAR FY25，哪家更高？", "看分部营收，两家都列一下。", False),
    ("ORBIT 和 POLAR FY25，哪家更高？两家的风险也讲一下。", "看合并营收。", False),
])
def test_confirmation_keeps_comparison_and_rejects_additional_scope(catalog, origin, reply, matched):
    pending = PendingClarification(
        id="known-pending", originating_turn_id="turn-1", scope_revision=1,
        unresolved_fields=["scope"], question="要比较哪个指标？",
    )
    conversation = Conversation(
        id="session", owner_id="owner", created_at="today", default_as_of=NOW, revision=1, pending=pending,
    )
    prior = turn(origin, 1, TurnResult(
        outcome="clarification_required", pending=pending, disclosure_as_of=NOW,
    ))
    current = turn(reply, 2, clarification_id=pending.id)
    prepared = prepare_research_turn(conversation, current, [prior], layered_baselines=True)
    result = bind_followup(prepared, current, catalog)
    if matched:
        assert result.history_id == prior.id
        assert result.task.operation == "difference" and result.task.metric == "revenue"
        assert {(target.ticker, target.year) for target in result.task.targets} == {("ORBIT", 2025), ("POLAR", 2025)}
    else:
        assert result is None


@pytest.mark.parametrize(("reply", "matched"), [
    ("请把信息截至日改为 2026-02-26，再给我 FY25 的经营活动现金流同比差额。", True),
    ("请把信息截至日改为 2026-02-26，再给我 FY25 经营活动现金流同比差额。", True),
    ("把信息截至日改为 2026-02-26，FY25 经营现金少了多少？", True),
    ("把信息截至日改为 2026-02-26，POLAR FY25 经营现金少了多少？", False),
    ("把信息截至日改为 2026-02-26，FY25 经营现金少了多少，原因呢？", False),
])
def test_annual_delta_preserves_source_verified_scope(catalog, reply, matched):
    old_date = date(2026, 2, 25)
    origin = "ORBIT FY24 和 FY25 经营活动现金流分别是多少？没有的先跳过。"
    prior = turn(origin, 1, TurnResult(
        outcome="partial_answer", disclosure_as_of=old_date, report_document_ids=["ORBIT_2024"],
        resolved_intent={
            "question": origin, "tickers": ["ORBIT"], "fact_years": [2024, 2025],
            "metric": "operating_cash_flow", "business_scope": "consolidated",
        },
    ))
    conversation = Conversation(id="session", owner_id="owner", created_at="today", default_as_of=old_date, revision=1)
    current = turn(reply, 2)
    prepared = prepare_research_turn(conversation, current, [prior], layered_baselines=True)
    result = bind_followup(prepared, current, catalog)
    if matched:
        assert prepared.cutoff.effective == date(2026, 2, 26)
        assert result.history_id == prior.id and result.task.metric == "operating_cash_flow"
        assert [target.year for target in result.task.targets] == [2025, 2024]
    else:
        assert result is None


@pytest.mark.parametrize(("middle_issuer", "reply", "expected"), [
    ("ORBIT", "先回到最初的现金购置毛额口径。FY25 以十亿美元给我一个数。", True),
    ("POLAR", "先回到最初的现金购置毛额口径。FY25 以十亿美元给我一个数。", False),
    ("ORBIT", "回到最初的现金购置净额口径。FY25 以十亿美元给我一个数。", False),
    ("ORBIT", "回到最初的现金购置毛额口径。FY25 以十亿美元给我一个数，再比较两个公司。", False),
])
def test_restore_prior_cash_formula_without_reusing_amounts(catalog, middle_issuer, reply, expected):
    origin = "ORBIT FY24 和 FY25 的自由现金流，用经营现金流减现金购建固定资产。"
    prior = turn(origin, 1, TurnResult(
        outcome="partial_answer", error_code="answer_schema_invalid",
        disclosure_as_of=NOW, report_document_ids=["ORBIT_2024", "ORBIT_2025"], prompt_id="decimal-v1",
        resolved_intent={
            "question": origin, "tickers": ["ORBIT"], "fact_years": [2024, 2025],
            "metric": "fcf", "business_scope": "consolidated", "formula": "fcf",
        },
    ))
    middle_text = f"{middle_issuer} 公司披露的自由现金流是多少？"
    middle = turn(middle_text, 2, TurnResult(
        outcome="answered", disclosure_as_of=NOW,
        resolved_intent={
            "question": middle_text, "tickers": [middle_issuer], "fact_years": [2025],
            "metric": "reported_free_cash_flow", "business_scope": "consolidated",
        },
    ))
    conversation = Conversation(id="session", owner_id="owner", created_at="today", default_as_of=NOW, revision=2)
    current = turn(reply, 3)
    prepared = prepare_research_turn(conversation, current, [middle, prior], layered_baselines=True)
    result = bind_followup(prepared, current, catalog)
    if expected:
        assert result.history_id == prior.id and result.usd_billions
        assert result.task.operation == "fcf" and result.task.targets[0].ticker == "ORBIT"
    else:
        assert result is None
