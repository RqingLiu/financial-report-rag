"""Execution boundaries for derived needs and current-turn output dimensions."""

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from finrag.agent.planner import Catalog, CompanyScope, Need, Plan, Request, Task
from finrag.core.config import ROOT
from finrag.core.files import read_jsonl
from finrag.core.models import Filing
from finrag.financial.facts import Fact
from finrag.financial.supervisor_skill import (
    DataProposal,
    SupervisorProposal,
    SupervisorSkill,
    consolidated_scope,
    numeric_binding,
    project_annual_operation,
    validate_delegation,
)
from finrag.financial.tools import Target, ToolCall, execute_tool, render_receipt, valid_receipt
from finrag.financial.workflow import (
    Dispatch,
    SupervisorPlan,
    authorized_assignment,
    explanation_sections,
    pinned_research_allowed,
    verified_fallback_sources,
)

CUTOFF = date(2026, 3, 1)


def test_adjacent_findings_only_share_a_heading_for_the_same_source_scope():
    delivered = {str(i): f"Finding [E{i}]" for i in range(1, 6)}
    labels = {k: "A" if k != "4" else "B" for k in delivered}
    docs = {"1": {"a1"}, "2": {"a1"}, "3": {"a2"}, "4": {"b1"}, "5": {"a2"}}
    fragments = explanation_sections(delivered, labels, docs)
    assert [s for s in fragments if s.startswith("Finding")] == list(delivered.values())
    assert [s for s in fragments if s.startswith("**")] == [
        "**A · 财报解释**", "**A · 财报解释**", "**B · 财报解释**", "**A · 财报解释**",
    ]


@pytest.fixture
def catalog():
    return Catalog([Filing.model_validate(row) for row in read_jsonl(ROOT / "data/sources.jsonl")])


def comparison(operation, metric, pairs):
    return ToolCall(operation=operation, metric=metric,
                    targets=[Target(ticker=t, year=y) for t, y in pairs])


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(("question", "unit", "formula", "expected"), [
    ("这次换成增加了多少美元？", "USD", "difference", "difference"),
    ("把增长率改为金额差额，用十亿美元。", "usd_billions", "difference", "difference"),
    ("Convert to the absolute change in USD.", "USD", "difference", "difference"),
    ("只看增长率。", "percent", "yoy", "yoy"),
    ("不用算增长率。两年相差多少美元？", "USD", "difference", "difference"),
    ("Ignore the growth rate, show the absolute change in USD.", "USD", "difference", "difference"),
    ("不要只看增长率，还要看金额差额。", None, None, None),
    ("不是不问增速了。还要金额差额。", None, None, None),
    ("Do not ignore the growth rate, also give the difference in USD.", None, None, None),
    ("Use percent instead.", "percent", "yoy", "yoy"),
    ("还要看百分比和差额。", None, None, None),
])
def test_historical_quote_cannot_override_current_output(catalog, reverse, question, unit, formula, expected):
    pair = (("MU", 2024), ("MU", 2023))
    choices = [comparison(op, "net_income", pair) for op in ("yoy", "difference")]
    if reverse:
        choices.reverse()
    need = Need(id="change", description="Annual change", source_quote="MU FY24 FY23 net income")
    context = SimpleNamespace(latest_focus=SimpleNamespace(fact_years=[2023, 2024]), latest_focus_turn_id="old")
    resolved = SimpleNamespace(
        data=DataProposal(tool=choices[0], alternate=choices[1], need_ids=[need.id]),
        retained_result_ids=[],
        intent=SimpleNamespace(tickers=["MU"], metric="net_income", business_scope="consolidated",
                               fact_years=[2023, 2024], history_source_turn_ids=["old"], unit=unit, formula=formula),
        research=SimpleNamespace(action="retrieve", needs=[need], period_basis="fact_fy", companies=[]),
    )
    request = Request(question=question, as_of=CUTOFF)
    assignment = validate_delegation(resolved, request, context, catalog)
    if expected is None:
        assert assignment is None
        return
    assert assignment.task.operation == expected and assignment.alternate is None
    assert assignment.objective == question
    assert assignment.deliveries[0].operation == expected
    contract = Dispatch(assignment.task, None, "test", deliveries=assignment.deliveries)
    state = {"plan": SupervisorPlan.from_dispatch(contract, "supervisor_model", CUTOFF),
             "delegation": assignment}
    assert authorized_assignment(state) == contract
    for changed in (replace(contract, task=next(t for t in choices if t != contract.task)),
                    replace(contract, report_ids=("wrong",)), replace(contract, deliveries=())):
        assert authorized_assignment({**state, "selected_dispatch": changed}) is None


def test_only_scoped_numeric_operands_can_cover_a_derived_need(catalog):
    pairs = [("MU", 2023), ("AMD", 2024)]
    tool = comparison("gross_margin", None, pairs)
    plan = Plan(
        action="retrieve", as_of=CUTOFF, period_basis="report_fy", period_interpretation="explicit",
        companies=[CompanyScope(ticker=t, source_mention=t, report_years=[y]) for t, y in pairs],
        needs=[Need(id=t, description="Gross margin", source_quote=f"{t} FY{y}") for t, y in pairs]
        + [Need(id="delta", description="Compare gross margins", source_quote="gap in percentage points")],
        tasks=[Task(id=t, tickers=[t], need_ids=[t], dense_queries=["gross profit"], keywords=["revenue"])
               for t, _ in pairs],
    )
    request = Request(question="MU FY2023 vs AMD FY2024 gross margin gap in percentage points", as_of=CUTOFF)
    resolved = SupervisorProposal(
        data=DataProposal(tool=tool, need_ids=["MU", "AMD", "delta"]),
        retained_result_ids=[], research=plan,
        intent={"question": request.question, "metric": "gross_margin", "business_scope": "consolidated",
                "tickers": ["MU", "AMD"], "fact_years": [2023, 2024]},
    )
    from finrag.financial.supervisor_skill import ExecutionIntent

    execution = ExecutionIntent(filings=[], metric_quote="gross margin", operation_quote="gap in percentage points",
                                values_for=[], refusal=None, cutoff_quote="")
    calculation = comparison("percentage_point_change", "gross_margin", pairs)
    typed = resolved.model_copy(update={"execution": execution,
                                        "data": resolved.data.model_copy(update={"tool": calculation})})
    assert SupervisorSkill.link_derived_need(typed, request, catalog)[1] == "delta"
    typed.execution = execution.model_copy(update={"operation_quote": "not in the request"})
    assert SupervisorSkill.link_derived_need(typed, request, catalog) is None
    fixed, key = SupervisorSkill.link_derived_need(resolved, request, catalog)
    assert key == "delta"
    assert [task.need_ids for task in fixed.research.tasks] == [["MU", key], ["AMD", key]]
    assert all(key not in task.need_ids for task in plan.tasks)
    context = SimpleNamespace(latest_focus=None)
    assert validate_delegation(fixed, request, context, catalog).deliveries[-1].unit == "percentage_points"
    swapped = comparison("gross_margin", None, [("MU", 2024), ("AMD", 2023)])
    fixed.data = fixed.data.model_copy(update={"tool": swapped})
    assert validate_delegation(fixed, request, context, catalog) is None
    resolved.research = plan.model_copy(update={"tasks": plan.tasks[:1]})
    assert SupervisorSkill.link_derived_need(resolved, request, catalog) is None
    resolved.research = plan
    plan.needs[-1].source_quote = "why the gap in percentage points"
    assert SupervisorSkill.link_derived_need(resolved, request.model_copy(
        update={"question": "why the gap in percentage points"}), catalog) is None


def fact(ticker, year, metric, value):
    return Fact(
        ticker=ticker, metric=metric, fact_fy=year, report_fy=year, start=date(year, 1, 1),
        end=date(year, 12, 31), filed=date(year+1, 2, 15), document_id=f"{ticker}-{year}",
        accession=f"{ticker}-{year}", document_hash="hash", source_url="https://example.org/filing",
        form="10-K", amends_document_id=None, concept=metric, taxonomy="test", context="test",
        anchor=ticker+metric, currency="USD", displayed=str(value), scale=0, value=Decimal(value),
        basis="original_annual",
    )


def annual_proposal(question, tool, tickers, years, *, residual=None):
    needs = [Need(id="amount", description="Annual amount", source_quote=question)]
    if residual:
        needs.append(Need(id="why", description="Explain the disclosure", source_quote=residual))
    plan = Plan(
        action="retrieve", as_of=CUTOFF, period_basis="report_fy", period_interpretation="explicit",
        companies=[CompanyScope(ticker=t, source_mention=t, report_years=[max(years)]) for t in tickers],
        needs=needs, tasks=[Task(id=n.id, tickers=tickers, need_ids=[n.id], dense_queries=["annual results"],
                                 keywords=["revenue"]) for n in needs],
    )
    raw = {
        "data": {"tool": tool, "need_ids": ["amount"], "research_depends_on_data": False},
        "retained_result_ids": [], "research": plan.model_dump(mode="json"),
        "intent": {"question": question, "metric": "revenue", "business_scope": "consolidated",
                   "tickers": tickers, "fact_years": years},
    }
    req = Request(question=question + (residual or ""), as_of=CUTOFF)
    return raw, req


def test_planner_only_repairs_one_extra_closing_brace_and_revalidates():
    raw, _ = annual_proposal("MU FY24 营收多少？", comparison("lookup", "revenue", [("MU", 2024)]).model_dump(),
                             ["MU"], [2024])
    body, audit = json.dumps(raw), {}
    repair = SupervisorProposal.parse_planner_reply(body + "} \n", audit)
    assert repair == SupervisorProposal.model_validate_json(body)
    assert audit == {"syntax_repair": "one_extra_closing_brace"}
    for invalid in [body + "}}", body + " explanation", body[:-1], body + "{}", '{"intent":{}}}']:
        with pytest.raises(ValidationError):
            SupervisorProposal.parse_planner_reply(invalid)
    raw["data"]["tool"]["operation"] = "unrecognized"
    assert SupervisorProposal.parse_planner_reply(json.dumps(raw) + "}", audit).data is None
    assert audit["data_rejection"] == "invalid_optional_tool"


def test_metric_and_scope_aliases_require_agreement_with_the_local_need():
    assert consolidated_scope("合并损益表（consolidated statements of income）")
    assert not consolidated_scope("合并利润表（segment results）")
    assert numeric_binding("毛利率 (gross margin)", "gross_margin", "年报的毛利率是多少？", [])
    assert not numeric_binding("毛利率 (gross profit)", "gross_margin", "毛利率", [])
    assert numeric_binding("合并存货", "inventory", "年末合并存货余额", [])
    assert not numeric_binding("合并存货", "inventory", "合并存货减值准备", [])
    assert not numeric_binding("inventory", "inventory", "期末存货跌价准备", [])
    why = [SimpleNamespace(source_quote="为什么调整了折旧？")]
    assert numeric_binding("合并净利润；折旧 调整", "net_income", "合并净利润是多少？", why)
    assert not numeric_binding("合并净利润；营收", "net_income", "合并净利润是多少？", why)
    assert not numeric_binding("合并净利润；折旧", "net_income", "合并净利润和毛利", why)


def test_multiple_issuers_get_their_own_prior_and_verified_rate(catalog):
    tickers = ["MU", "AMD"]
    tool = {"operation": "yoy", "metric": "revenue", "targets": [{"ticker": t, "year": 2024} for t in tickers]}
    question = "只看 FY24 年报，MU 和 AMD 的营收各自同比增长百分之几？"
    raw, req = annual_proposal(question, tool, tickers, [2023, 2024])
    audit = {}
    plan = SupervisorProposal.parse_planner_reply(json.dumps(raw), audit)
    assert audit["target_expansion"] == "consecutive_years_per_issuer"
    context = SimpleNamespace(latest_focus=None)
    dispatch = validate_delegation(plan, req, context, catalog, audit=audit)
    assert "separate_issuer_growth" in audit["bindings"]
    assert [(t.ticker, t.year) for t in dispatch.task.targets] == [(t, y) for t in tickers for y in [2024, 2023]]
    assert set(dispatch.report_ids) == {"MU_FY2024", "AMD_FY2024"}
    for invalid in ["MU 和 AMD FY24 营收各自同比增长百分之几？", question + "再给出原值。",
                    question.replace("营收", "分部营收"), question.replace("各自", ""), question.replace("AMD", "NVDA")]:
        raw, changed = annual_proposal(invalid, tool, tickers, [2023, 2024])
        assert validate_delegation(SupervisorProposal.model_validate(raw), changed, context, catalog) is None
    with pytest.raises(ValidationError):
        ToolCall.model_validate(tool)
    with pytest.raises(ValidationError):
        comparison("yoy", "revenue", [("AB", 2025), ("AB", 2024), ("XY", 2025), ("XY", 2023)])


def test_annual_pairs_cannot_borrow_a_peer_or_unrelated_annual_report():
    from finrag.financial.delivery import FinancialDelivery, scoped_receipt

    call = comparison("yoy", "revenue", [(t, y) for t in ["ABC", "XYZ"] for y in [2024, 2023]])
    facts = []
    for ticker, current in [("ABC", 90), ("XYZ", 150)]:
        latest = fact(ticker, 2024, "revenue", current)
        earlier = fact(ticker, 2023, "revenue", 100).model_copy(update={
            "basis": "comparative_annual", "filed": latest.filed, "report_fy": 2024,
            "document_id": latest.document_id, "accession": latest.accession,
        })
        facts.extend((latest, earlier))
    pins = ("ABC-2024", "XYZ-2024")
    result = execute_tool(call, facts, CUTOFF, pins)
    assert [row.value for row in result.values] == [-10, 50]
    assert "各公司财年结束日" not in render_receipt(result)
    assert valid_receipt(call, result, CUTOFF, pins)
    assert not valid_receipt(call, result, date(2024, 12, 31), pins)
    result.values[0].value = Decimal(50)
    assert not valid_receipt(call, result, CUTOFF, pins)
    requirements = [FinancialDelivery(need_id=t.ticker, metric="revenue", targets=(t, p), operation="yoy",
                                      unit="percent") for t, p in call.year_pairs()]
    for bad in [{"accession": "other"}, {"value": Decimal(0)}, {"end": date(2023, 10, 1)},
                {"currency": "EUR"}, {"document_id": "ABC-2023"}, {"basis": "original_annual"}]:
        partial = execute_tool(call, [*facts[:3], facts[3].model_copy(update=bad)], CUTOFF, pins)
        assert partial.missing and len(partial.values) == 1
        assert scoped_receipt(requirements, partial, "yoy")[1] == {"ABC": "complete", "XYZ": "missing"}


def test_join_keeps_requested_rates_when_the_spread_shares_one_need(catalog):
    from finrag.financial.delivery import financial_deliveries, scoped_receipt

    call = comparison("gross_margin", None, [("ABC", 2025), ("ABC", 2024)])
    facts = [fact("ABC", year, metric, amount) for year, profit in [(2024, -2), (2025, 4)]
             for metric, amount in [("gross_profit", profit), ("revenue", 10)]]
    result = execute_tool(call, facts, CUTOFF, rate_delta=True)
    need = Need(id="comparison", description="Compare", source_quote="两年毛利率分别是多少？相差几个百分点？")
    requested = financial_deliveries(call, [need], "source", (), catalog, CUTOFF)
    verified, status = scoped_receipt(requested, result, "gross_margin")
    assert status == {"comparison": "complete"}
    assert all(v in render_receipt(verified) for v in ("-20.00%", "40.00%", "+60.00 个百分点"))
    for index in range(3):
        incomplete = result.model_copy(update={"values": [v for i, v in enumerate(result.values) if i != index]})
        assert scoped_receipt(requested, incomplete, "gross_margin")[1]["comparison"] == "partial"
    need.source_quote = "两年毛利率只看相差几个百分点"
    spread = financial_deliveries(call, [need], "source", (), catalog, CUTOFF)
    assert [r.unit for r in scoped_receipt(spread, result, "gross_margin")[0].values] == ["percentage_points"]


@pytest.mark.parametrize("condition, expected", [
    ("只解释营收较低的那家，为什么费用上升？", "lower"),
    ("只解释营收较高的那家，为什么费用上升？", "higher"),
    ("只解释毛利较高的那家，为什么费用上升？", None),
    ("只解释营收增速较高的那家，为什么费用上升？", None),
    ("只解释季度营收较高的那家，为什么费用上升？", None),
    ("只解释 FY23 营收较高的那家，为什么费用上升？", None),
])
def test_dependent_explanation_uses_only_the_verified_ranking(catalog, condition, expected):
    tool = comparison("lookup", "revenue", [("MU", 2024), ("AMD", 2024)])
    raw, req = annual_proposal("MU 和 AMD FY24 的营收是多少？", tool.model_dump(), ["MU", "AMD"], [2024],
                               residual=condition)
    delegation = validate_delegation(SupervisorProposal.model_validate(raw), req, SimpleNamespace(latest_focus=None), catalog)
    if expected is None:
        assert delegation is None
    else:
        assert delegation.select_peer == expected and delegation.depends_on_data
        assert delegation.task.operation == "difference"
        assert [n.id for n in delegation.research.plan.needs] == ["why"]


@pytest.mark.parametrize("mode", ["shared", "separate", "other_metric", "other_year", "rate"])
def test_ranking_split_into_per_issuer_needs_requires_one_literal_objective(catalog, mode):
    peers = ["NVDA", "MU"]
    quote = "NVDA 和 MU FY24 合并营收哪家高？"
    if mode == "rate":
        quote = "NVDA 和 MU FY24 合并营收增速哪家高？"
    if mode == "other_metric":
        quote = "NVDA 和 MU FY24 合并营收及净利润哪家高？"
    tool = comparison("lookup", "revenue", [("NVDA", 2024), ("MU", 2023 if mode == "other_year" else 2024)])
    raw, req = annual_proposal(quote, tool.model_dump(), peers, [2024], residual="只解释较高那家的成本结构。")
    raw["data"]["need_ids"].append("second")
    raw["research"]["tasks"][0]["need_ids"].append("second")
    other = "MU 的营收" if mode == "separate" else quote
    raw["research"]["needs"].append({"id": "second", "description": "MU revenue", "source_quote": other})
    proposal = SupervisorProposal.model_validate(raw)
    audit = {}
    assignment = validate_delegation(proposal, req, SimpleNamespace(latest_focus=None), catalog, audit=audit)
    if mode != "shared":
        assert assignment is None
        return
    assert assignment.select_peer == "higher" and assignment.depends_on_data
    assert assignment.task.operation == "difference"
    assert [n.need_id for n in assignment.deliveries] == ["amount", "second"]
    assert all(n.operation == "issuer_comparison" for n in assignment.deliveries)
    assert [n.id for n in assignment.research.plan.needs] == ["why"]
    assert "shared_ranking_quote" in audit["bindings"]


@pytest.mark.parametrize("mode", ["absolute", "percentage", "reported", "unrelated", "nonconsecutive"])
def test_tool_accepts_only_an_explicit_two_year_cash_proxy_delta(catalog, mode):
    years = [2024, 2022 if mode == "nonconsecutive" else 2023]
    call = comparison("fcf", None, [("MU", year) for year in years])
    objective = {"reported": "公司披露的自由现金流差额", "unrelated": "经营现金流差额",
                 "percentage": "自由现金流差额和增长率"}.get(mode, "自由现金流差额")
    ask = f"MU FY2024 和 FY{years[1]}，经营现金流减现金购建固定资产支出，计算{objective}"
    raw, req = annual_proposal(ask, call.model_dump(), ["MU"], years)
    raw["research"]["needs"][0]["source_quote"] = objective
    raw["intent"]["metric"] = "fcf"
    assignment = validate_delegation(SupervisorProposal.model_validate(raw), req, SimpleNamespace(latest_focus=None), catalog)
    if mode == "absolute":
        assert assignment and assignment.deliveries[0].reduction == "difference"
    else:
        assert assignment is None


def test_relative_period_and_missing_fact_fallback_stay_in_a_single_report(catalog):
    tool = comparison("difference", "revenue", [("AMD", 2024), ("AMD", 2023)])
    raw, req = annual_proposal("AMD FY24 合并营收比上一年多了多少美元？", tool.model_dump(), ["AMD"], [2023, 2024])
    plan = SupervisorProposal.model_validate(raw)
    context = SimpleNamespace(latest_focus=None)
    delegation = validate_delegation(plan, req, context, catalog)
    assert delegation.strict_filing and delegation.report_ids == ("AMD_FY2024",)
    named, pinned = annual_proposal("只用 AMD FY24 年报，营收比上年多了多少美元？",
                                    tool.model_dump(), ["AMD"], [2023, 2024])
    assert validate_delegation(SupervisorProposal.model_validate(named), pinned, context, catalog).strict_filing
    assignment = Dispatch(tool, None, "test", report_ids=delegation.report_ids, deliveries=delegation.deliveries,
                          strict_filing=True)
    assert pinned_research_allowed(assignment, plan, catalog, CUTOFF)
    assert not pinned_research_allowed(replace(assignment, report_ids=("AMD_FY2023",)), plan, catalog, CUTOFF)
    filing = catalog.by_id[assignment.report_ids[0]]
    evidence = {**filing.model_dump(), "document_id": filing.id, "citation": "E1"}
    result = SimpleNamespace(answer="Revenue [E1]", report_document_ids=[filing.id])
    assert verified_fallback_sources(assignment, result, [evidence], catalog, CUTOFF)
    assert not verified_fallback_sources(assignment, result, [evidence], catalog, date(2024, 12, 31))
    for wrong in [{"citation": "E2"}, {"document_id": "AMD_FY2023"}, {"ticker": "MU"}, {"fiscal_year": 2025},
                  {"source_url": "https://example.org/other"}]:
        assert not verified_fallback_sources(assignment, result, [{**evidence, **wrong}], catalog, CUTOFF)
    plan.data.tool = comparison("difference", "revenue", [("AMD", 2024), ("AMD", 2022)])
    assert validate_delegation(plan, req, context, catalog) is None


@pytest.mark.parametrize("reverse", [True, False])
def test_peer_spread_uses_unrounded_rates_and_validates_both_sides(reverse):
    pairs = [("AB", 2025), ("XY", 2023)]
    facts = [fact(t, y, m, v) for (t, y), profit in zip(pairs, [1, 2], strict=True)
             for m, v in [("gross_profit", profit), ("revenue", 3)]]
    call = comparison("gross_margin", None, pairs[::-1] if reverse else pairs)
    result = execute_tool(call, facts, CUTOFF, rate_delta=True)
    assert valid_receipt(call, result, CUTOFF, rate_delta=True)
    text = render_receipt(result)
    assert "XY FY2023 比 AB FY2025 高 **33.33 个百分点**" in text
    assert "2025-12-31" in text and "2023-12-31" in text
    assert result.values[-1].value.quantize(Decimal("0.01")) == Decimal("33.33" if reverse else "-33.33")
    assert not valid_receipt(call, result, date(2025, 12, 31), rate_delta=True)
    result.values[-1].value = Decimal("33.34")
    assert not valid_receipt(call, result, CUTOFF, rate_delta=True)
    partial = execute_tool(call, facts[:-1], CUTOFF, rate_delta=True)
    assert partial.missing and len(partial.values) == 1 and "个百分点" not in render_receipt(partial)


@pytest.mark.parametrize("ask", [
    "AMD 和 MU FY24 哪家营收增长更多？",
    "AMD 和 MU FY24 哪家合并营收同比更高？",
    "AMD 和 MU FY24 谁的营收占比更高？",
    "AMD and MU FY24, which had higher revenue growth?",
    "AMD 和 MU FY24 哪家季度营收更高？",
])
def test_peer_amount_lookup_does_not_answer_rate_change_or_quarter_ranking(catalog, ask):
    tool = comparison("lookup", "revenue", [("AMD", 2024), ("MU", 2024)])
    plan = Plan(
        action="retrieve", as_of=CUTOFF, period_basis="report_fy", period_interpretation="explicit",
        companies=[CompanyScope(ticker=t, source_mention=t, report_years=[2024]) for t in ["AMD", "MU"]],
        needs=[Need(id="sales", description="Rank revenue", source_quote=ask)],
        tasks=[Task(id="all", tickers=["AMD", "MU"], need_ids=["sales"], dense_queries=["consolidated sales"],
                    keywords=["revenue"])],
    )
    resolved = SupervisorProposal(
        data=DataProposal(tool=tool, need_ids=["sales"]), retained_result_ids=[], research=plan,
        intent={"question": ask, "metric": "revenue", "business_scope": "consolidated",
                "tickers": ["AMD", "MU"], "fact_years": [2024]},
    )
    req = Request(question=ask, as_of=CUTOFF)
    assert validate_delegation(resolved, req, SimpleNamespace(latest_focus=None), catalog) is None


@pytest.mark.parametrize("has_resolution", [False, True])
def test_explanation_prompt_does_not_reassign_whole_turn_to_research(has_resolution):
    import copy
    import json

    from finrag.agent.nodes import research_input
    from finrag.answering.generation import answer_messages

    numeric = "Compute current and prior net profit in USD billions."
    disclosure = "Compare the timing of expense recognition under both policies."
    scope = "FY2024 comparison in the FY2025 filing"
    need = Need(id="policy", description=disclosure, source_quote="Explain the two policies.")
    source = {
        "inputs": {"original_question": numeric + " " + need.source_quote, "as_of": "2026-02-28",
                   "reading_context": "Accounting policies", "confirmed_context": {"report_document_id": "ABC_FY2025"}},
        "plan": {"as_of": "2026-02-28", "companies": [{"ticker": "ABC", "report_years": [2025]}],
                 "excluded_tickers": ["XYZ"], "needs": [need.model_dump()], "tasks": [{"dense_queries": [numeric]}],
                 "temporal_scope": {"source": "user_question", "analysis_period": scope,
                                    "source_quote": numeric, "rationale": numeric},
                 "period_basis": "mixed", "period_interpretation": numeric,
                 "limitations": ["Do not infer quarterly amounts."]},
        "calculation_results": [{"description": numeric}],
        "runtime_evidence": [{"text": "The policy changed.", "citation": "E1"}],
    }
    if has_resolution:
        source["conversation_resolution"] = {"intent": {
            "question": numeric, "tickers": ["ABC"], "fact_years": [2024], "metric": "net_income",
            "formula": "difference", "unit": "usd_billions", "history_source_turn_ids": ["prior"],
        }}
    original = copy.deepcopy(source)
    plan = SimpleNamespace(needs=[need])
    ctx = SimpleNamespace(data=source, explanation_only=True)
    worker = research_input(ctx, plan)
    for compact in (False, True):
        content = answer_messages(worker, compact_payload=compact)[1]["content"]
        assert all(marker not in content for marker in (numeric, "net_income", "difference", "usd_billions"))
        payload = json.loads(content)
        assert payload["question"] == disclosure and payload["plan"]["needs"] == original["plan"]["needs"]
        assert payload["plan"]["temporal_scope"] == {"analysis_period": scope, "source": "user_question"}
        for key in ("companies", "excluded_tickers", "period_basis", "limitations"):
            assert payload["plan"][key] == original["plan"][key]
        assert payload["confirmed_context"] == original["inputs"]["confirmed_context"]
        assert payload["evidence"] == original["runtime_evidence"]
        if has_resolution:
            assert payload["resolved_intent"] == {"tickers": ["ABC"], "fact_years": [2024]}
    assert source == original
    ctx.explanation_only = False
    assert research_input(ctx, plan) is source
    assert answer_messages(research_input(ctx, plan)) == answer_messages(original)


@pytest.mark.parametrize(("operation", "metric", "targets"), [
    ("percentage_point_change", "revenue", [("X", 2025), ("X", 2024)]),
    ("difference", "net_margin", [("X", 2025), ("X", 2024)]),
    ("yoy", "gross_margin", [("X", 2025), ("X", 2024)]),
    ("yoy", "fcf", [("X", 2024), ("X", 2025)]),
    ("average", "net_margin", [("X", 2025), ("Y", 2024)]),
    ("average", "revenue", [("X", 2025), ("X", 2023)]),
    ("average", "fcf", [("X", 2025)]),
    ("average", "fcf", [("X", y) for y in range(2019, 2026)]),
    ("average", "unknown", [("X", 2024), ("X", 2025)]),
])
def test_invalid_metric_compositions_never_compile(operation, metric, targets):
    with pytest.raises(ValidationError):
        comparison(operation, metric, targets)


@pytest.mark.parametrize("fault", [
    "currency", "missing", "wrong_document", "revision", "cutoff", "conflict", "bad_period", "late",
])
def test_average_never_silently_drops_or_substitutes_a_year(fault):
    call = comparison("average", "net_margin", [("PINE", y) for y in (2025, 2024, 2023)])
    facts = [fact("PINE", y, m, v) for y in (2023, 2024, 2025)
             for m, v in (("net_income", y - 2024), ("revenue", 7))]
    pins = sorted({f.document_id for f in facts})
    cutoff = CUTOFF
    if fault == "cutoff":
        cutoff = date(2025, 12, 31)
    elif fault == "missing":
        facts.pop(2)
    elif fault == "conflict":
        facts.append(facts[2].model_copy(update={"value": Decimal(23)}))
    else:
        changes = {
            "currency": {"currency": "EUR"},
            "wrong_document": {"document_id": "other"},
            "revision": {"accession": "amended"},
            "bad_period": {"start": date(2024, 1, 3)},
            "late": {"filed": date(2026, 3, 2)},
        }
        facts[2] = facts[2].model_copy(update=changes[fault])
    result = execute_tool(call, facts, cutoff, pins)
    assert not result.values and result.missing


@pytest.mark.parametrize("delta", [-7, 0, 11])
def test_reduction_recomputed_from_sources_with_order_direction_and_scale(delta):
    from finrag.financial.delivery import (
        check_displayed_results,
        financial_deliveries,
        scoped_receipt,
    )

    call = comparison("difference", "fcf", [("ORBIT", 2025), ("ORBIT", 2024)])
    facts = [fact("ORBIT", y, m, v * 10**9) for y, total in [(2024, 41), (2025, 41 + delta)]
             for m, v in [("operating_cash_flow", total), ("cash_ppe", 10)]]
    receipt = execute_tool(call, facts, CUTOFF)
    row, = receipt.values
    assert row.value == Decimal(delta) * 10**9 and valid_receipt(call, receipt, CUTOFF)
    assert row.direction == ("increase" if delta > 0 else "decrease" if delta < 0 else "unchanged")
    for mutation in ({"direction": None}, {"inputs": row.inputs[::-1]}, {"operands": row.operands[::-1]},
                     {"reduction": "average"}, {"value": row.value + 1}, {"unit": "%"}):
        tampered = receipt.model_copy(update={"values": [row.model_copy(update=mutation)]})
        assert not valid_receipt(call, tampered, CUTOFF)
    need = Need(id="need", source_quote="自由现金流差额", description="Annual change")
    ds = financial_deliveries(call, [need], "usd_billions", (), Catalog([]), CUTOFF)
    verified, status = scoped_receipt(ds, receipt, call.operation)
    text = render_receipt(verified, usd_billions=True)
    assert f"{delta:+} 十亿 USD" in text
    check_displayed_results(ds, verified, status, text, True)
    assert status == {"need": "complete"}
    for corrupted in (text.replace(f"{delta:+}", "+99"), text.replace("十亿", "百万"), text.replace("#", "#bad")):
        state = dict(status)
        check_displayed_results(ds, verified, state, corrupted, True)
        assert state == {"need": "partial"}


@pytest.mark.parametrize(("metric", "operation", "objective"), [
    ("net_margin", "average", "三年的加权平均净利率"),
    ("gross_margin", "average", "毛利率变化了多少个百分点"),
    ("net_income", "average", "净利润分别是多少"),
    ("fcf", "yoy", "公司披露的自由现金流增长率"),
    ("net_margin", "percentage_point_change", "净利率增速"),
    ("fcf", "difference", "经营现金流减现金购建固定资产支出，自由现金流增长率"),
])
def test_planner_cannot_assign_a_different_calculation(catalog, metric, operation, objective):
    call = comparison(operation, metric, [("MU", 2025), ("MU", 2024)])
    raw, req = annual_proposal(f"MU FY2025 和 FY2024 {objective}", call.model_dump(), ["MU"], [2025, 2024])
    raw["intent"]["metric"] = metric
    assert validate_delegation(SupervisorProposal.model_validate(raw), req,
                               SimpleNamespace(latest_focus=None), catalog) is None


def test_average_needs_an_unambiguous_filing_version(catalog):
    call = comparison("average", "net_margin", [("AMD", 2025), ("AMD", 2024)])
    for name, accepted in [("年报", False), ("10-K", True)]:
        raw, req = annual_proposal(f"AMD FY2025 {name}。FY2024、FY2025 净利率算术平均值",
                                   call.model_dump(), ["AMD"], [2025, 2024])
        raw["intent"]["metric"] = "net_margin"
        audit = {}
        assignment = validate_delegation(SupervisorProposal.model_validate(raw), req,
                                         SimpleNamespace(latest_focus=None), catalog, audit=audit)
        if accepted:
            assert assignment.strict_filing and assignment.report_ids == ("AMD_FY2025",)
        else:
            assert assignment is None and audit["data_rejection"] == "unresolved_filing_identity"


def test_provider_contract_separates_annual_metric_from_operation():
    schema = SupervisorSkill.response_type.model_json_schema()
    assert {"data", "execution"} <= set(schema["required"])
    worker = schema["$defs"]["WorkerAssignment"]
    assert set(worker["properties"]) == set(worker["required"]) == {
        "need_ids", "tool", "research_depends_on_data",
    }
    raw, _ = annual_proposal("MU FY2024 营收？", comparison("lookup", "revenue", [("MU", 2024)]).model_dump(),
                             ["MU"], [2024])
    # Previously recorded responses remain readable, but new requests advertise a required contract.
    assert SupervisorSkill.response_type.parse_planner_reply(json.dumps(raw)).execution is None
    with pytest.raises(ValidationError):
        SupervisorSkill.response_type.model_validate(raw)
    raw["execution"] = {"filings": [], "metric_quote": "营收", "operation_quote": "", "values_for": ["amount"],
                        "refusal": None, "cutoff_quote": ""}
    SupervisorSkill.response_type.model_validate(raw)
    raw["data"]["tool"]["operation"] = "fcf"
    with pytest.raises(ValidationError):
        SupervisorSkill.response_type.model_validate(raw)
    raw["data"]["tool"]["operation"] = "lookup"
    raw["data"]["display"] = "usd_billions"
    with pytest.raises(ValidationError):
        SupervisorSkill.response_type.model_validate(raw)
    raw["data"] = None
    SupervisorSkill.response_type.model_validate(raw)


@pytest.mark.parametrize(("question", "metric", "operation"), [
    ("NVDA FY2025 和 FY2024 合并净利润的平均值？", "net_income", "average"),
    ("NVDA FY2024、FY2025 合并营收差额？", "revenue", "difference"),
    ("NVDA FY2025、FY2024 毛利率变动了几个百分点？", "gross_margin", "percentage_point_change"),
    ("NVDA FY2025 对 FY2024 经营现金流同比增速？", "operating_cash_flow", "yoy"),
])
def test_only_uniquely_supported_omitted_annual_work_is_recovered(catalog, question, metric, operation):
    raw, request = annual_proposal(question, {}, ["NVDA"], [2024, 2025])
    raw["intent"]["metric"] = metric
    del raw["data"]
    audit = {}
    result = SupervisorSkill.response_type.parse_planner_reply(json.dumps(raw), audit)
    assert audit["data_field"] == "omitted"
    projected = project_annual_operation(result, request, catalog, audit)
    assert projected is not None
    assignment = validate_delegation(projected, request, SimpleNamespace(latest_focus=None), catalog)
    assert assignment and assignment.task.operation == operation
    assert [t.year for t in assignment.task.targets] == [2025, 2024]
    assert assignment.need_ids == ("amount",) and assignment.research is None
    raw["data"] = None
    result = SupervisorSkill.response_type.parse_planner_reply(json.dumps(raw), audit)
    assert audit["data_field"] == "declined"
    assert project_annual_operation(result, request, catalog, audit) is None


@pytest.mark.parametrize("text", [
    "NVDA FY2025 和 FY2024 合并营收平均值及差额",
    "NVDA FY2025 和 FY2024 分部营收平均值",
    "NVDA FY2025 和 FY2024 营收平均值和净利润",
    "NVDA FY2025 和 FY2024 营收平均值，并说明风险",
    "NVDA FY2025 和 FY2024 营收加权平均值",
    "NVDA FY2025 和 FY2023 营收平均值",
    "NVDA 和 MU FY2025 和 FY2024 营收平均值",
    "NVDA FY2025 和 FY2024 不要算营收平均值",
])
def test_no_annual_projection_for_ambiguous_or_conflicting_scope(catalog, text):
    raw, req = annual_proposal(text, {}, ["NVDA"], [2024, 2025])
    del raw["data"]
    audit = {}
    plan = SupervisorSkill.response_type.parse_planner_reply(json.dumps(raw), audit)
    assert project_annual_operation(plan, req, catalog, audit) is None


def test_duplicate_metric_can_never_replace_a_conflicting_target(catalog):
    raw, req = annual_proposal("NVDA FY2025 和 FY2024 毛利率的平均值？", {
        "metric": "gross_margin", "operation": "gross_margin",
        "targets": [{"ticker": "NVDA", "year": 2025}, {"ticker": "NVDA", "year": 2024}],
    }, ["NVDA"], [2025, 2024])
    raw["intent"]["metric"] = "gross_margin"
    for ticker in ("NVDA", "MU"):
        raw["data"]["tool"]["targets"][0]["ticker"] = ticker
        audit = {}
        plan = SupervisorSkill.response_type.parse_planner_reply(json.dumps(raw), audit)
        assert audit["data_field"] == "invalid" and plan.data is None
        projection = project_annual_operation(plan, req, catalog, audit)
        if ticker == "NVDA":
            assert projection.data.tool.operation == "average"
        else:
            assert projection is None


def test_filing_constraint_is_not_a_research_need_but_an_explanation_is(catalog):
    tool = comparison("lookup", "revenue", [("NVDA", 2025)]).model_dump()
    for extra in ("只用 FY2025 10-K", "解释增长原因"):
        raw, req = annual_proposal("NVDA FY2025 营收多少？", tool, ["NVDA"], [2025], residual=extra)
        audit = {}
        assignment = validate_delegation(SupervisorProposal.model_validate(raw), req,
                                         SimpleNamespace(latest_focus=None), catalog, audit=audit)
        assert assignment and assignment.need_ids == ("amount",)
        if extra.startswith("只用"):
            assert not assignment.research and audit["source_constraint_ids"] == ["why"]
            assert assignment.report_ids == ("NVDA_FY2025",)
        else:
            assert [n.id for n in assignment.research.plan.needs] == ["why"]
            assert not any("amount" in t.need_ids for t in assignment.research.plan.tasks)


def test_retrieval_applies_the_same_exclusive_version_before_dense_and_fts(catalog):
    from finrag.agent.planner import PipelineConfig, PlanRejected
    from finrag.retrieval.search import prepare_searches

    filing = catalog.by_id["NVDA_FY2025"]
    amended = filing.model_copy(update={"form": "10-K/A", "id": "amended"})
    both = Catalog([filing, amended])
    raw, req = annual_proposal("NVDA 只用 FY2025 10-K，解释市场风险", {}, ["NVDA"], [2025])
    plan = Plan.model_validate(raw["research"])
    config = PipelineConfig(fts_weight=1)
    for version, expected in (("10-K", filing.id), ("10-K/A", amended.id)):
        request = req.model_copy(update={"question": req.question.replace("10-K", version)})
        jobs = prepare_searches(plan, both, config, request=request)
        assert {job["method"] for job in jobs} == {"dense", "fts"}
        assert all(job["documents"] == [expected] for job in jobs)
    with pytest.raises(PlanRejected, match="exclusive_filing_unavailable"):
        prepare_searches(plan, Catalog([amended]), config, request=req)
    assert all(len(j["documents"]) == 2 for j in prepare_searches(plan, both, config))


@pytest.mark.parametrize(("phrase", "accepted"), [
    ("算术均值", True), ("三期平均数", True), ("加权平均数", False), ("几何平均", False),
])
def test_execution_intent_preserves_supported_reductions(catalog, phrase, accepted):
    operation = comparison("average", "gross_margin", [("MU", 2023), ("MU", 2024)])
    question = f"MU FY2023 和 FY2024 毛利率的{phrase}"
    raw, req = annual_proposal(question, operation.model_dump(), ["MU"], [2023, 2024])
    raw["intent"]["metric"] = "gross_margin"
    raw["execution"] = {"filings": [], "metric_quote": "毛利率", "operation_quote": phrase,
                            "values_for": [], "refusal": None, "cutoff_quote": ""}
    resolved = SupervisorSkill.response_type.parse_planner_reply(json.dumps(raw))
    assignment = validate_delegation(resolved, req, SimpleNamespace(latest_focus=None), catalog)
    assert bool(assignment) is accepted
    if accepted:
        assert assignment.deliveries[0].operation == "average"


@pytest.mark.parametrize("phrase", ["调整后合并净利润", "合并经营利润", "基本每股收益", "净利率", "分部净利润"])
def test_field_agreement_alone_does_not_authorize_net_income(catalog, phrase):
    question = f"MU FY2024 {phrase}是多少？"
    tool = comparison("lookup", "net_income", [("MU", 2024)])
    raw, req = annual_proposal(question, tool.model_dump(), ["MU"], [2024])
    raw["intent"]["metric"] = "net_income"
    for typed in (False, True):
        if typed:
            raw["execution"] = {"filings": [], "metric_quote": phrase, "operation_quote": "", "values_for": ["amount"],
                                    "refusal": None, "cutoff_quote": ""}
        result = SupervisorProposal.model_validate(raw)
        assert validate_delegation(result, req, SimpleNamespace(latest_focus=None), catalog) is None


def test_capabilities_match_registered_calculations_and_prompt():
    from typing import get_args

    from finrag.financial.tools import METRICS, AnnualMetric, registered_metrics

    assert {key for group in get_args(AnnualMetric) for key in get_args(group)} == set(METRICS)
    assert registered_metrics() in SupervisorSkill.instructions
    for key, spec in METRICS.items():
        assert key + "=" + spec.label in registered_metrics()
        assert "[" + ",".join(spec.operations) + "]" in registered_metrics()
        assert set(spec.inputs) <= METRICS.keys()
        assert ("percentage_point_change" in spec.operations) == (spec.method == "ratio")


@pytest.mark.parametrize("bad_field", [
    {"operation_quote": " "}, {"metric_quote": "营业收入"}, {"operation_quote": "同比增速"},
    {"values_for": ["unknown"]}, {"values_for": ["amount", "amount"]}, {"refusal": "unsupported"},
    {"research_focus": {"amount": "drivers"}}, {"research_focus": {"unknown": "entities"}},
])
def test_reject_unbound_execution_fields(catalog, bad_field):
    tool = comparison("average", "revenue", [("MU", 2023), ("MU", 2024)])
    raw, req = annual_proposal("MU FY2023 和 FY2024 营收的算术平均数", tool.model_dump(), ["MU"], [2023, 2024])
    raw["execution"] = {"filings": [], "metric_quote": "营收", "operation_quote": "算术平均数",
                        "values_for": [], "refusal": None, "cutoff_quote": ""}
    ctx = SimpleNamespace(latest_focus=None)
    assert validate_delegation(SupervisorProposal.model_validate(raw), req, ctx, catalog)
    raw["execution"].update(bad_field)
    assert not validate_delegation(SupervisorProposal.model_validate(raw), req, ctx, catalog)


@pytest.mark.parametrize(("operation", "question", "expected"), [
    ("difference", "MU FY2023 和 FY2024 营业收入相差多少美元？", True),
    ("average", "MU FY2023 和 FY2024 营收的平均数是多少？", True),
    ("average", "MU FY2023 和 FY2024 各自的营收是多少？", False),
    ("difference", "MU FY2023 和 FY2024 净利润相差多少美元？", False),
    ("difference", "MU FY2023 和 FY2024 营收增长率是多少？", False),
    ("difference", "MU FY2023 和 FY2025 营收相差多少美元？", False),
    ("difference", "AMD FY2023 和 FY2024 营收相差多少美元？", False),
    ("difference", "MU FY2023 和 FY2024 分部收入相差多少美元？", False),
])
def test_numeric_intent_uses_assigned_span_without_duplicate_quotes(catalog, operation, question, expected):
    from finrag.financial.supervisor_skill import ExecutionIntent

    tool = comparison(operation, "revenue", [("MU", 2024), ("MU", 2023)])
    raw, req = annual_proposal(question, tool.model_dump(), ["MU"], [2023, 2024])
    raw["execution"] = {"filings": [], "values_for": [], "refusal": None, "cutoff_quote": ""}
    assert not {"metric_quote", "operation_quote"} & ExecutionIntent.model_json_schema()["properties"].keys()
    audit = {}
    assignment = validate_delegation(SupervisorProposal.model_validate(raw), req,
                                     SimpleNamespace(latest_focus=None), catalog, audit=audit)
    assert bool(assignment) is expected, audit
    if expected:
        assert audit["intent_source"] == "assigned_need"
        assert assignment.deliveries[0].operation == operation


def test_historical_cutoff_can_only_confirm_an_existing_date():
    from finrag.agent.conversation_cutoff import resolve_cutoff
    from finrag.financial.workflow import cutoff_matches

    quote = "信息截至 2025 年 7 月 3 日"
    ctx = SimpleNamespace(recent_users=[SimpleNamespace(turn_id="past", question=quote + "，列出可用年报")])
    intent = SimpleNamespace(history_source_turn_ids=["past"])
    req = Request(question="那另一份呢？", as_of="2025-07-03")
    cutoff = resolve_cutoff(req.question, req.as_of)
    assert cutoff_matches(quote, req, cutoff, ctx, intent)
    assert not cutoff_matches("2025", req, cutoff, ctx, intent)
    assert not cutoff_matches(quote, req, cutoff, ctx, SimpleNamespace(history_source_turn_ids=[]))
    moved = Request(question=req.question, as_of="2025-07-04")
    assert not cutoff_matches(quote, moved, resolve_cutoff(moved.question, moved.as_of), ctx, intent)


def test_supervisor_never_guesses_the_sign_of_reversed_annual_change(catalog):
    call = comparison("difference", "net_income", [("MU", 2023), ("MU", 2024)])
    raw, req = annual_proposal("MU FY2023 to FY2024 net income difference?", call.model_dump(), ["MU"], [2023, 2024])
    raw["intent"]["metric"] = "net_income"
    raw["execution"] = {"filings": [], "values_for": [], "refusal": None, "cutoff_quote": ""}
    audit = {}
    ctx = SimpleNamespace(latest_focus=None)
    assert not validate_delegation(SupervisorProposal.model_validate(raw), req, ctx, catalog, audit=audit)
    assert audit["data_rejection"] == "inconsistent_annual_direction"
    raw["data"]["tool"]["targets"].reverse()
    assert validate_delegation(SupervisorProposal.model_validate(raw), req, ctx, catalog)


@pytest.mark.parametrize("text, valid", [
    ("截至 2026 年 3 月 1 日，核对已披露金额", True),
    ("As of March 1, 2026, compare expenses", True),
    ("截至 2026 年 2 月 28 日，核对已披露金额", False),
    ("不要截至 2026 年 3 月 1 日，核对已披露金额", False),
    ("截至 2026 年 3 月 1 日之前，核对已披露金额", False),
    ("截至 2026 年 3 月 1 日，同时看到 2026-03-02", False),
    ("财年截至 2026 年 3 月 1 日，核对金额", False),
])
def test_confirmation_can_only_echo_one_whole_existing_date(text, valid):
    from finrag.agent.conversation_cutoff import confirms_existing_date

    quote = "As of March 1, 2026" if text.startswith("As") else text[text.index("截至"):].split("，")[0].removesuffix("之前")
    assert confirms_existing_date(text, quote, CUTOFF) is valid


@pytest.mark.parametrize("report, year, valid", [(2024, 2024, True), (2024, 2023, False), (2025, 2025, False)])
def test_yoy_requires_the_pinned_annual_pair(catalog, report, year, valid):
    tool = comparison("yoy", "revenue", [("AMD", year), ("AMD", year - 1)])
    q = f"用 AMD FY{report} 年报的合并营收算同比增速，并列出两年金额。"
    raw, req = annual_proposal(q, tool.model_dump(), ["AMD"], [report])
    raw["intent"]["fact_years"] = [year, year - 1]
    raw["execution"] = {"filings": [], "values_for": ["amount"], "refusal": None, "cutoff_quote": ""}
    d = validate_delegation(SupervisorProposal.model_validate(raw), req, SimpleNamespace(latest_focus=None), catalog)
    assert bool(d) is valid
    if valid:
        assert d.strict_filing and d.report_ids == (f"AMD_FY{report}",)


@pytest.mark.parametrize("metric, valid", [("毛利率", True), ("毛利率同比增速", False)])
def test_ranked_rates_are_not_growth_rates(catalog, metric, valid):
    tool = comparison("percentage_point_change", "gross_margin", [("MU", 2024), ("AMD", 2024)])
    q = f"MU 和 AMD FY24 哪家的{metric}更高？列出各自的百分比和相差几个百分点。"
    raw, req = annual_proposal(q, tool.model_dump(), ["MU", "AMD"], [2024])
    raw["intent"]["metric"] = "gross_margin"
    raw["execution"] = {"filings": [], "values_for": ["amount"], "refusal": None, "cutoff_quote": ""}
    d = validate_delegation(SupervisorProposal.model_validate(raw), req, SimpleNamespace(latest_focus=None), catalog)
    assert bool(d) is valid
    if valid:
        assert d.deliveries[0].unit == "percentage_points"
        assert d.deliveries[0].outputs == ("values", "result")


def test_only_deduplicate_adjacent_identical_text_within_one_scope():
    result = explanation_sections({"a": "same", "b": "same", "c": "same"}, {"a": "X", "b": "X", "c": "X"},
                                  {"a": {"x1"}, "b": {"x1"}, "c": {"x2"}})
    assert result.count("same") == 2


@pytest.mark.parametrize("condition, expected", [
    ("仅分析营收较低的那家", "AMD"),
    ("只讨论营收更高的那家", "MU"),
    ("只分析毛利更高的那家", None),
    ("仅分析营收增速更高的那家", None),
])
def test_multiple_explanations_filter_on_two_verified_lookups(catalog, condition, expected):
    from finrag.financial.explanation import ranked_explanation
    from finrag.serving.resources import load_config

    tool = comparison("lookup", "revenue", [("MU", 2025), ("AMD", 2024)])
    objective = "它如何确认销售和退货？"
    raw, req = annual_proposal("MU FY25 与 AMD FY24 的营收分别是多少？", tool.model_dump(),
                               ["MU", "AMD"], [2024, 2025], residual=objective)
    raw["research"]["companies"][1]["report_years"] = [2024]
    raw["research"]["needs"].append({"id": "returns", "description": "Returns policy", "source_quote": objective})
    raw["research"]["tasks"][1]["need_ids"].append("returns")
    raw["data"]["research_depends_on_data"] = True
    req.question = req.question.replace(objective, condition + "，" + objective)
    d = validate_delegation(SupervisorProposal.model_validate(raw), req, SimpleNamespace(latest_focus=None), catalog)
    if expected is None:
        assert not d
        return
    assert d.task.operation == "lookup"
    config = load_config(ROOT / "configs/conversation-memory-evaluation.json").pipeline
    for amount in [10, 12]:
        receipt = execute_tool(tool, [fact("MU", 2025, "revenue", amount), fact("AMD", 2024, "revenue", 10)], CUTOFF)
        handoff, request, status = ranked_explanation(d.research, receipt, d.select_peer, catalog, config)
        if amount == 10:
            assert status == "tie" and not handoff and not request
        else:
            assert status == "verified_peer"
            assert [c.ticker for c in handoff.plan.companies] == [expected]
            assert all(t.tickers == [expected] for t in handoff.plan.tasks)
            assert set(handoff.documents) == {"why", "returns"}
            assert all({catalog.by_id[x].ticker for x in docs} == {expected} for docs in handoff.documents.values())


@pytest.mark.parametrize("placement", ["inside", "separate", "numeric_scope", "invented_scope", "leading_scope"])
def test_ranked_explanation_owns_its_business_subject_only(catalog, placement):
    q = "MU FY2025 与 AMD FY2024 的合并营收分别是多少？"
    objective = "它服务业务的合同怎么确认？"
    condition = "仅分析营收更低的那家，"
    call = comparison("lookup", "revenue", [("MU", 2025), ("AMD", 2024)])
    if placement == "numeric_scope":
        q = q.replace("合并营收", "服务业务的营收")
    raw, req = annual_proposal(q, call.model_dump(), ["MU", "AMD"], [2025, 2024], residual=objective)
    req.question = q + condition + objective
    if placement == "leading_scope":
        req.question = "只看服务业务，" + req.question
    if placement == "inside":
        raw["research"]["needs"][1]["source_quote"] = condition + objective
    raw["research"]["companies"][1]["report_years"] = [2024]
    raw["research"]["tasks"][1]["tickers"] = ["MU"]
    raw["intent"]["business_scope"] = "服务业务" if placement != "invented_scope" else "Hardware"
    raw["data"]["research_depends_on_data"] = True
    raw["execution"] = {"filings": [], "values_for": ["amount"], "refusal": None, "cutoff_quote": "",
                        "research_focus": {"why": "entities"}}
    audit = {}
    d = validate_delegation(SupervisorProposal.model_validate(raw), req, SimpleNamespace(latest_focus=None),
                            catalog, audit=audit)
    if placement not in {"inside", "separate"}:
        assert d is None
    else:
        assert d.select_peer == "lower"
        assert set(d.research.plan.tasks[0].tickers) == {"AMD", "MU"}
        assert audit["business_scope_owner"] == "research"


@pytest.mark.parametrize("amounts", [(10, 17), (17, 10), (10, 10), (-5, -10)])
@pytest.mark.parametrize("mode", ["rank", "values", "difference"])
def test_order_does_not_imply_a_published_subtraction(catalog, amounts, mode):
    from finrag.financial.delivery import check_displayed_results, receipt_display, scoped_receipt

    tickers = ["MU", "AMD"]
    call = comparison("difference" if mode == "difference" else "lookup", "revenue",
                      [(ticker, 2024) for ticker in tickers])
    q = "MU 和 AMD FY24 合并营收哪家低？" + {
        "values": "列出两家金额。", "difference": "相差多少美元？", "rank": "",
    }[mode]
    raw, req = annual_proposal(q, call.model_dump(), tickers, [2024])
    raw["execution"] = {"values_for": ["amount"] if mode == "values" else [],
                        "filings": [], "cutoff_quote": "", "refusal": None}
    assignment = validate_delegation(SupervisorProposal.model_validate(raw), req,
                                     SimpleNamespace(latest_focus=None), catalog)
    assert assignment and assignment.task.operation == "difference"
    facts = []
    for ticker, amount in zip(tickers, amounts, strict=True):
        filing = catalog.by_id[f"{ticker}_FY2024"]
        facts.append(fact(ticker, 2024, "revenue", amount * 10**6).model_copy(update={
            "document_id": filing.id, "accession": filing.accession,
        }))
    receipt = execute_tool(assignment.task, facts, CUTOFF)
    needs = assignment.deliveries
    receipt, status = scoped_receipt(needs, receipt, "difference")
    views = receipt_display(needs, receipt, "difference")
    assert views[0].order_only == (mode != "difference")
    text = render_receipt(receipt, display=views)
    assert all(f"#{t}revenue" in text for t in tickers)
    assert ("相差" in text) == (mode == "difference" and amounts[0] != amounts[1])
    if mode != "difference":
        assert ("百万 USD" in text) == (mode == "values")
        if amounts[0] == amounts[1]:
            assert "持平" in text and "较低" not in text
        else:
            for t, v in zip(tickers, amounts, strict=True):
                label = "较低" if v == min(amounts) else "较高"
                assert t + (f" {v} 百万 USD" if mode == "values" else "") + " " + label in text
    check_displayed_results(needs, receipt, status, text, False, selected_operation="difference")
    assert status == {"amount": "complete"}
    check_displayed_results(needs, receipt, status, text.replace("#MUrevenue", "#other"), False,
                            selected_operation="difference")
    assert status == {"amount": "partial"}


@pytest.mark.parametrize("visible", ["LIME", "PLUM"])
@pytest.mark.parametrize("operation", ["yoy", "lookup"])
def test_display_and_citation_integrity_are_local_to_each_need(visible, operation):
    from finrag.financial.delivery import (
        FinancialDelivery,
        check_displayed_results,
        receipt_display,
        scoped_receipt,
    )

    tickers = ["LIME", "PLUM"]
    call = comparison(operation, "revenue", [(ticker, year) for ticker in tickers for year in (2025, 2024)])
    facts = [fact(t, y, "revenue", v * 10**6).model_copy(update={"anchor": f"{t}-{y}"})
             for t, amount in zip(tickers, [90, 120], strict=True) for y, v in [(2025, amount), (2024, 100)]]
    needs = [
        FinancialDelivery(need_id=t, metric="revenue", targets=tuple(x for x in call.targets if x.ticker == t),
                          operation=operation, unit="percent" if operation == "yoy" else "source",
                          outputs=("values",) if operation == "lookup" else
                          ("values", "result") if t == visible else ("result",))
        for t in tickers
    ]
    receipt, status = scoped_receipt(needs, execute_tool(call, facts, CUTOFF), operation)
    views = receipt_display(needs, receipt, operation)
    text = render_receipt(receipt, display=views)
    if operation == "yoy":
        assert "-10.00%" in text and "20.00%" in text
        assert text.count("百万 USD") == 2
        assert f"{visible} FY2024 为 100 百万 USD" in text
    for t in tickers:
        assert f"#{t}-2025" in text and f"#{t}-2024" in text
    check_displayed_results(needs, receipt, status, text, False, selected_operation=operation)
    assert status == {"LIME": "complete", "PLUM": "complete"}
    clean = check_displayed_results(needs, receipt, status, text.replace(f"#{visible}-2025", "#invalid"), False,
                                      selected_operation=operation)
    assert "#invalid" not in clean and f"#{visible}-2025" not in clean
    assert all(f"#{other}-2025" in clean for other in tickers if other != visible)
    assert status == {t: "partial" if t == visible else "complete" for t in tickers}
