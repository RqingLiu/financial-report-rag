from datetime import date

import pytest
from test_planning import filing

from finrag.agent.conversation_planning import (
    ConversationPlanningContext,
    PriorUserTurn,
    plan_conversation_request,
)
from finrag.agent.group_scope import propose_group_plan
from finrag.agent.planner import Catalog, PipelineConfig, Request
from finrag.agent.state import ResolvedIntent


def group_context(parts=("Networks", "Devices"), raw=None):
    first = raw or f"ACME FY2025 {parts[0]} and {parts[1]} separately, please."
    catalog = Catalog([filing("ACME", 2025, "2026-02-20"), filing("ACME", 2024)])
    context = ConversationPlanningContext(
        latest_focus=ResolvedIntent(
            question=first,
            tickers=["ACME"],
            fact_years=[2025],
            metric="net sales",
            business_scope=f"{parts[0]} and {parts[1]} segments",
        ),
        latest_focus_turn_id="first",
        recent_users=[PriorUserTurn(turn_id="first", question=first)],
    )
    return context, catalog


@pytest.mark.parametrize("descriptor", ("", " (reported separately)"))
def test_group_plan_preserves_scope_and_uses_the_same_report_for_comparison(tmp_path, descriptor):
    context, catalog = group_context()
    context.latest_focus.business_scope += descriptor
    request = Request(
        question="Show the combined operating profit for those two businesses.",
        as_of="2026-07-01",
    )
    result, event = plan_conversation_request(
        request, context, catalog, PipelineConfig(), None, tmp_path, group_scope=True
    )
    assert result.intent.business_scope == "Networks + Devices"
    assert result.intent.metric == "经营利润" and event["model_called"] is False
    assert result.research.companies[0].report_years == [2025]
    assert all("Networks + Devices" in query for query in result.research.tasks[0].dense_queries)

    anchors = [*context.recent_users, PriorUserTurn(turn_id="second", question=request.question)]
    following = context.model_copy(
        update={
            "recent_users": anchors,
            "latest_focus": result.intent,
            "latest_focus_turn_id": "second",
        }
    )
    compare = Request(
        question="Difference from the previous fiscal year using the same basis?",
        as_of=request.as_of,
    )
    resolved, event = plan_conversation_request(
        compare, following, catalog, PipelineConfig(), None, tmp_path, group_scope=True
    )
    assert event["operation"] == "prior_year_change"
    assert resolved.intent.fact_years == [2025, 2024]
    assert resolved.research.companies[0].report_years == [2025]
    assert resolved.intent.history_source_turn_ids == ["first", "second"]


@pytest.mark.parametrize(
    "question",
    [
        "Show the combined operating profit for those three businesses.",
        "Show the total company operating profit.",
        "Show the combined operating profit for those two businesses and Data Center.",
        "合并经营利润是多少？",
        "这两块合起来赚多少？",
        "跟前一年用同一个口径差多少？",
    ],
)
def test_group_plan_leaves_other_asks_to_the_model(question):
    previous, catalog = group_context()
    assert not propose_group_plan(Request(question=question, as_of="2026-07-01"), previous, catalog)


def test_group_plan_rejects_unavailable_reports_ambiguous_antecedents_and_new_scope():
    current = Request(question="这两块合计营收多少？", as_of="2026-07-01")
    explicit, catalog = group_context(
        ("云业务", "安全业务"), "看 ACME 的云业务和安全业务，各列利润。"
    )
    candidate = propose_group_plan(current, explicit, catalog)
    assert candidate.parts == ("云业务", "安全业务")
    assert candidate.intent.metric == "收入"
    assert not propose_group_plan(
        current.model_copy(update={"as_of": date(2025, 8, 1)}), explicit, catalog
    )
    negated, _ = group_context(
        ("Networks", "Devices"), "ACME regions Networks and Devices, exclude Networks."
    )
    assert not propose_group_plan(current, negated, catalog)
    wrong_issuer = explicit.model_copy(
        update={
            "latest_focus": explicit.latest_focus.model_copy(update={"tickers": ["ACME", "OTHER"]}),
        }
    )
    assert not propose_group_plan(current, wrong_issuer, catalog)


def test_structured_scope_survives_serialization_and_preserves_punctuation():
    from finrag.agent.group_scope import bind_members
    from finrag.agent.state import ComparisonBasis

    parts = ["R&D", "Compute/Storage", "Field Services"]
    ctx, _ = group_context(raw="ACME R&D, Compute/Storage, and Field Services for FY2025.")
    focus = ctx.latest_focus.model_copy(update={"business_members": parts, "business_scope": None})
    bound = bind_members(focus, ctx.recent_users)
    assert ResolvedIntent.model_validate_json(bound.model_dump_json()).business_members == parts
    assert bound.business_scope == " + ".join(parts)
    basis = ComparisonBasis(ticker="ACME", business_scope=bound.business_scope, business_members=parts,
                            metric="revenue", base_fiscal_year=2025, presentation="reported")
    assert ComparisonBasis.model_validate_json(basis.model_dump_json()).business_members == parts
    with pytest.raises(ValueError, match="comparison_group_mismatch"):
        ComparisonBasis.model_validate({**basis.model_dump(), "business_scope": "Other"})
    for bad in [parts[:1], ["Cloud", "cloud "], ["", "X"], parts + ["New", "Other"]]:
        with pytest.raises(ValueError):
            ResolvedIntent.model_validate({**bound.model_dump(), "business_members": bad})


@pytest.mark.parametrize(("question", "expected"), [
    ("ACME Networks and Devices", ["Networks", "Devices"]),
    ("ACME Networks/Devices", []),
    ("ACME Networks and Devices excluding Devices", []),
    ("ACME Networks only", []),
    ("ACME Networks and DevicesPlus", []),
])
def test_legacy_labels_need_a_user_source(question, expected):
    from finrag.agent.group_scope import bind_members

    ctx, _ = group_context(raw=question)
    ctx.latest_focus.business_scope = "Networks; Devices"
    assert bind_members(ctx.latest_focus, ctx.recent_users).business_members == expected
    assert bind_members(ctx.latest_focus, []).business_members == []


def test_display_label_cannot_expand_an_explicit_group():
    from finrag.agent.group_scope import bind_members

    context, _ = group_context()
    focus = context.latest_focus
    focus.business_members = ["Networks", "Devices"]
    assert bind_members(focus, context.recent_users).business_members == focus.business_members
    focus.business_scope = "Networks + Devices + Cloud"
    assert not bind_members(focus, context.recent_users).business_members
