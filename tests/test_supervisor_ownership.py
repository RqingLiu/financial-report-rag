"""Cross-check delegation with synthetic peer names, periods and amounts."""

from decimal import Decimal
from types import SimpleNamespace

import pytest
from test_financial_workers import explanation_fixture
from test_supervisor_delivery import comparison
from test_supervisor_history_scope import followup

from finrag.agent.conversation_planning import research_writer_plan
from finrag.agent.planner import Need, PipelineConfig
from finrag.agent.state import ComparisonSources
from finrag.answering.money_scale import reconcile_operand_scales
from finrag.financial.explanation import review_explanation
from finrag.financial.research_scope import bind_research_scope, shared_comparison
from finrag.financial.supervisor_skill import (
    DataProposal,
    SupervisorProposal,
    anchored_growth,
    binds_metric,
    project_numeric_needs,
    validate_delegation,
)
from finrag.retrieval.selection import comparison_recovery


@pytest.mark.parametrize("mode", ["match", "stale", "cutoff", "span", "other", "excluded", "covered", "rejected"])
def test_recover_only_current_candidate_from_bound_report(mode):
    p, _, _, turns, catalog = followup("Compare", ["PINE"], ["RIVER", "PINE"], 2024)
    snap = turns[0].result.presentation
    refs = ComparisonSources(snap.as_of, tuple(snap.citations.values()))
    plan = p.research
    if mode == "cutoff":
        plan.as_of = plan.as_of.replace(year=2025)
    if mode == "excluded":
        plan.excluded_tickers = ["PINE"]
    store = SimpleNamespace(publication=lambda _: {"signature": "old" if mode == "stale" else "snapshot"})
    candidate = SimpleNamespace(id="c", document_id="PINE_FY2024",
                                spans=[{"block_id": "b", "start": 20 if mode == "span" else 0, "end": 26}])
    hits = [SimpleNamespace(chunk=candidate)]
    event = [{"candidate_issues": [{"chunk_id": "c", "reason": (
        "rerank_schema_invalid" if mode == "other" else "rerank_direct_without_need_or_lines"
    )}]}]
    grades = {"c": {"s": 0}} if mode == "rejected" else {}
    if mode == "covered":
        hits.append(SimpleNamespace(chunk=SimpleNamespace(id="other", document_id="PINE_FY2024")))
        grades["other"] = {"s": 3}
    picked = comparison_recovery(refs, plan, hits, grades, event, catalog, store)
    assert picked == ("c" if mode == "match" else None)


def test_history_overrides_catalog_recency_only_for_an_explicit_same_filing():
    raw, req, ctx, turns, catalog = followup(
        "只看 RIVER，这个金额同比增长率是多少？用同一份年报。", ["PINE", "RIVER"], ["RIVER"], 2025,
    )
    original = SupervisorProposal.model_validate(raw.model_dump())
    pinned = anchored_growth(original, req, ctx, catalog, turns)
    assert original.intent.fact_years == [2025]
    assert pinned.intent.fact_years == [2024, 2023]
    verified = validate_delegation(pinned, req, ctx, catalog, prior_turns=turns)
    assert verified.strict_filing and verified.report_ids == ("RIVER_FY2024",)
    changed = req.model_copy(update={"question": req.question + "改用FY2025。"})
    assert anchored_growth(original, changed, ctx, catalog, turns) is None
    assert anchored_growth(original, req, ctx, catalog, []) is None
    turns[0].result.report_document_ids.append("RIVER_FY2025")
    assert anchored_growth(original, req, ctx, catalog, turns) is None


def combined(quote, residual, metric="revenue"):
    raw, req, _ctx, _turns, catalog = followup(quote + "；" + residual, ["RIVER"], ["RIVER"], 2024)
    raw.research.needs[0].source_quote = quote
    raw.research.needs.append(Need(id="n2", description=residual, source_quote=residual))
    raw.intent.business_scope = "consolidated；Cloud"
    proposal = SupervisorProposal.model_validate(raw.model_dump())
    proposal.data = DataProposal(tool=comparison("lookup", metric, [("RIVER", 2024)]), need_ids=["n1"])
    return project_numeric_needs(proposal, req, catalog)


def test_ownership_is_local_to_numeric_quote():
    proposed = combined("RIVER FY2024 合并营收多少美元", "Cloud 的合同期限如何")
    assert proposed.intent.business_scope == "consolidated"
    assert proposed.data.need_ids == ["n1"]
    assert proposed.research.needs[1].source_quote == "Cloud 的合同期限如何"


@pytest.mark.parametrize("quote", [
    "RIVER FY2024 分部营收多少美元", "PINE FY2024 合并营收多少美元", "RIVER FY2025 合并营收多少美元",
    "RIVER FY2024 合并营收增速", "RIVER FY2024 调整后合并营收多少美元",
])
def test_do_not_substitute_a_different_scope_year_or_rate(quote):
    assert combined(quote, "Cloud 的合同期限如何") is None


def test_explicit_currency_scale_needs_both_the_citation_and_same_filing_operand():
    text = "两期为12.3亿与150亿美元[E1]。"
    evidence = {"E1": "$12.3 billion and $15 billion"}
    values = [Decimal(12329000000)]
    corrected, edits = reconcile_operand_scales(text, evidence, values)
    assert corrected == "两期为123亿美元与150亿美元[E1]。" and len(edits) == 1
    for sources, amounts in [({}, values), (evidence, [Decimal(12400000000)]),
                             (evidence, [*values, Decimal(1230000000)])]:
        assert reconcile_operand_scales(text, sources, amounts) == (text, [])


def test_consolidation_prefix_needs_independent_support():
    assert binds_metric("consolidated net sales", "revenue", "合并净销售额")
    assert not binds_metric("consolidated net sales", "revenue", "分部净销售额")
    assert not binds_metric("consolidated net sales", "net_income", "合并净利润")


@pytest.mark.parametrize(("connector", "expected"), [("以及", True), ("、", True), ("。再讲", False), ("，另查", False)])
def test_scope_follows_coordinated_requests_only(connector, expected):
    fields = ["比较计量依据", "确认时间"]
    needs = [Need(id=str(i), source_quote=q, description=q) for i, q in enumerate(fields)]
    assert shared_comparison(connector.join(fields), needs) == expected


@pytest.mark.parametrize("mode", ["direct", "different_quote", "unresolved", "default", "dependency"])
def test_scoped_writer_for_one_user_anchored_request(mode):
    text = "RIVER FY25 的运输成本如何归类？"
    p, request, context, _, _ = followup(text, ["PINE"], ["RIVER"], 2025)
    if mode == "different_quote":
        p.research.needs[0].source_quote = "unsupported"
    elif mode == "unresolved":
        context.comparison_status = "missing"
    elif mode == "default":
        p.research.temporal_scope.source = "catalog_default"
    elif mode == "dependency":
        p.research.tasks[0].depends_on = ["previous"]
    before = p.model_dump()
    writing = research_writer_plan(p, request, context)
    if mode == "direct":
        assert writing["needs"] == [{"id": "n1", "role": "request", "source_quote": text}]
        assert writing["source_reports"] == {"RIVER": [2025]}
        assert "tasks" not in writing
    else:
        assert writing is None
    assert p.model_dump() == before


@pytest.mark.parametrize("extra", ["给出金额差额", "给出金额差额和变化原因", "给出 FY2023 的金额差额"])
def test_peer_delta_can_only_absorb_the_same_annual_comparison(extra):
    peers = ["PINE", "RIVER"]
    quote = "PINE 和 RIVER 的 FY2024 合并净利润哪家更多？"
    raw, req, _, _, catalog = followup(quote + extra, peers, peers, 2024, metric="net_income")
    raw.research.needs[0].source_quote = quote
    raw.research.needs.append(Need(id="n2", description=extra, source_quote=extra))
    proposal = SupervisorProposal.model_validate(raw.model_dump())
    proposal.data = DataProposal(tool=comparison("lookup", "net_income", [(t, 2024) for t in peers]), need_ids=["n1"])
    projected = project_numeric_needs(proposal, req, catalog)
    if extra == "给出金额差额":
        assert projected.data.tool.operation == "difference"
        assert projected.data.need_ids == ["n1", "n2"]
    else:
        assert projected is None


@pytest.mark.parametrize("nested", [True, False])
def test_comparison_preserves_each_dimension_without_extending_an_unrelated_task(nested):
    question = "换到 RIVER FY25，也调整了吗？比较方向和范围。另查增速。"
    p, req, ctx, turns, cat = followup(question, ["PINE"], ["RIVER"], 2025)
    p.research.needs[0].source_quote = "比较方向和范围"
    p.research.needs.append(Need(id="n2", description="other", source_quote="范围" if nested else "另查增速"))
    p.research.tasks[0].need_ids.append("n2")
    fixed, audit = bind_research_scope(p, req, ctx, turns, cat, PipelineConfig())
    if nested:
        assert audit["delivery_need_ids"] == ["n1", "n2"]
        assert fixed.intent.tickers == ["RIVER", "PINE"]
    else:
        assert not audit and fixed is p


@pytest.mark.parametrize("dependent", [True, False])
def test_peer_history_tasks_are_not_replayed_as_current_requests(dependent):
    p, req, ctx, turns, cat = followup(
        "这份报告提到的费用属于当期吗？", ["PINE", "RIVER"], ["PINE", "RIVER"], 2024,
    )
    p.research.needs.append(Need(id="old", source_quote=ctx.latest_focus.question, description="rank peers"))
    task = p.research.tasks[0]
    p.research.tasks.insert(0, task.model_copy(update={"id": "history", "need_ids": ["old"]}))
    if dependent:
        task.depends_on = ["history"]
    fixed, audit = bind_research_scope(p, req, ctx, turns, cat, PipelineConfig())
    if dependent:
        assert fixed is p and not audit
    else:
        assert [t.id for t in fixed.research.tasks] == [task.id]
        assert audit["history_support_only_need_ids"] == ["old"]
        assert fixed.intent.tickers == ["PINE"]


def test_contrast_restores_only_a_unique_literal_passage():
    handoff, draft = explanation_fixture(
        "Compare warranty and membership policies.", "Unsupported wording；Membership fees are deferred[E1].",
    )
    handoff.plan.needs[0].description = "Compare recognition of warranty expenses and membership fees"
    source = "Warranty expenses are accrued immediately, whereas membership fees are deferred."
    evidence = {"citation": "E1", "document_id": "ORBIT_FY2025", "text": source}
    accepted, _, _, audit = review_explanation(handoff, draft, [evidence])
    assert source in accepted["why"] and "Unsupported" not in accepted["why"]
    assert audit["source_recoveries"][0]["kind"] == "source_contrast"
    for other in [source + " " + source.replace("immediately", "later"), source.replace("fees", "fees of $80"),
                  "Other costs were stable, whereas membership fees increased."]:
        assert "source_recoveries" not in review_explanation(handoff, draft, [dict(evidence, text=other)])[3]


def test_narrow_explanation_keeps_offsets_and_explicitly_requested_background():
    from finrag.financial.explanation import focus_findings

    driver = "本期增长主要由销售量提升驱动[E1]。"
    offset = "成本方面，原材料上涨抵消了部分增益[E2]。"
    other = "市场背景方面，行业将于下年举办年度大会[E3]。"
    detail = "产品方面，服务增长直接贡献了本期增量[E4]。"
    statements = [driver, offset, other, detail]
    assert focus_findings("为何增长？", statements, {}) == [driver, offset, detail]
    assert focus_findings("为何增长？再解释市场背景。", statements, {}) == statements
    assert focus_findings("为何增长？", [other], {}) == [other]
    assert focus_findings("这个变化是怎么来的", statements, {}, focus="drivers") == [driver, offset, detail]
    assert focus_findings("为何增长？", statements, {}, focus="full") == statements


def test_narrow_identity_requires_cited_names_and_preserves_restrictions():
    from finrag.financial.explanation import focus_findings

    names = "客户包括甲（Acme）和乙（Bravo）[E1]。"
    aside = "这些公司的分布集中于北方[E2]。"
    hedge = "但分布信息不代表客户总部所在地[E3]。"
    lines = [names, aside, hedge]
    sources = {"E1": {"text": "The customers include Acme and Bravo."}}
    assert focus_findings("客户有哪些？", lines, sources) == [names, hedge]
    assert focus_findings("客户有哪些？分布如何？", lines, sources) == lines
    assert focus_findings("客户有哪些？", lines, {"E1": {"text": "Acme"}}) == lines
    assert focus_findings("请列举主要客户", lines, sources, focus="entities") == [names, hedge]
    for separator in ("，", "；", "。", "？"):
        q = f"客户有哪些{separator}分布如何？"
        assert focus_findings(q, lines, sources, focus="entities") == lines
        assert focus_findings(q, lines, sources, focus="full") == lines


@pytest.mark.parametrize("joiner", [" & ", " and "])
@pytest.mark.parametrize("mode", ["broadened", "literal", "unrelated", "comparison", "rounded", "required"])
def test_group_driver_cannot_reassign_a_member_rate(joiner, mode):
    label = joiner.join(["Industrial", "Services"])
    quote = "Services demand rose by 6.50% due to higher renewal volume."
    source = {"citation": "E1", "document_id": "ORBIT_FY2025",
              "text": f"{label}\n{label} gross margin was 21%.\n{quote}"}
    statement = f"{label} revenue was driven by 6.5% demand growth[E1]."
    if mode == "literal":
        statement = f"“{quote}”[E1]。"
    if mode == "unrelated":
        statement = "Demand rose by 6.5% due to higher renewal volume[E2]."
    if mode == "comparison":
        statement = "Services demand rose by 6.5%[E1]."
    if mode == "rounded":
        statement = "集团收入主要受需求增长6.50％推动[E1]。"
    question = "请量化收入增长的贡献" if mode == "required" else "What changed?"
    handoff, draft = explanation_fixture(question, "Services demand rose[E1]. " + statement)
    other = {**source, "citation": "E2", "text": quote}
    findings, missing, _, audit = review_explanation(handoff, draft, [source, other])
    blocked = mode in ("broadened", "rounded", "required")
    assert bool(audit["discarded_unverified_attributions"]) == blocked
    assert (statement in findings["why"]) != blocked
    assert missing == (["why"] if mode == "required" else [])
