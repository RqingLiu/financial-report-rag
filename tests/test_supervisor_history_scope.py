"""Offline handoff checks with synthetic issuers, filings, and cash flows."""

from datetime import date

import pytest
from test_conversation_planning import AS_OF, intent, receipt, turn
from test_planning import filing
from test_supervisor_delivery import comparison, fact

from finrag.agent.conversation_planning import (
    ConversationPlanningContext,
    reconcile_provenance,
    validate_conversation_plan,
)
from finrag.agent.planner import Catalog, Need, PipelineConfig, PlanRejected, Request
from finrag.agent.state import TurnResult
from finrag.financial.delivery import (
    check_displayed_results,
    filing_scope,
    financial_deliveries,
    requests_amounts,
    scoped_receipt,
)
from finrag.financial.research_scope import bind_research_scope
from finrag.financial.supervisor_skill import inherited_growth_proposal, validate_delegation
from finrag.financial.tools import execute_tool, render_receipt
from finrag.retrieval.search import prepare_searches

CUTOFF = date.fromisoformat(AS_OF)


@pytest.mark.parametrize("mode", ["single", "new_period", "different", "multi_year", "confirmed", "unlinked"])
def test_empty_confirmed_quote_requires_unique_literal_history(mode):
    q = "去年的呢？" if mode == "new_period" else "它如何确认这笔成本？"
    raw, req, ctx, _, cat = followup(q, ["RIVER"], ["RIVER"], 2025 if mode == "different" else 2024)
    raw.research.temporal_scope.source = "confirmed_context"
    raw.research.temporal_scope.source_quote = ""
    if mode == "multi_year":
        ctx.recent_users[0].question += " and FY23"
    if mode == "confirmed":
        req.confirmed_context = {"report_years": [2025]}
    if mode == "unlinked":
        raw.intent.history_source_turn_ids = []
    fixed = reconcile_provenance(raw, req, ctx, cat)
    if mode == "single":
        assert fixed.research.temporal_scope.source_quote == "FY24"
        assert fixed.research.temporal_scope.source == "reading_context"
        validate_conversation_plan(fixed, req, ctx, cat, PipelineConfig())
    else:
        assert not fixed.research.temporal_scope.source_quote


@pytest.mark.parametrize("suffix,restore", [
    ("跟刚才 PINE 对比。", True),
    ("跟刚才 PINE FY25 对比。", False),
    ("跟刚才 PINE 对比，两家都按 FY25。", False),
    ("跟 PINE 对比。", False),
])
def test_new_issuer_year_does_not_re_date_a_named_history_peer(suffix, restore):
    q = "换到 RIVER FY25，" + suffix
    raw, req, ctx, turns, catalog = followup(q, ["PINE"], ["PINE", "RIVER"], 2025)
    raw.research.needs.append(Need(id="n2", description="PINE FY2025 costs", source_quote=suffix))
    task = raw.research.tasks[0]
    task.tickers = ["RIVER"]
    task.dense_queries = ["accounting policy"]
    task.keywords = ["costs"]
    raw.research.tasks.append(task.model_copy(update={"id": "peer", "tickers": ["PINE"], "need_ids": ["n2"]}))
    fixed, audit = bind_research_scope(raw, req, ctx, turns, catalog, PipelineConfig())
    if restore:
        assert audit["selected_reports"] == {"PINE": [2024], "RIVER": [2025]}
        assert fixed.research.tasks == raw.research.tasks
        assert "PINE FY2025" not in fixed.research.needs[1].description
    else:
        assert not audit and fixed is raw


def followup(question, prior, selected, year, metric="revenue"):
    sources = [filing("PINE", 2024), filing("RIVER", 2024), filing("RIVER", 2025)]
    catalog = Catalog([f.model_copy(update={"sha256": "a" * 64}) for f in sources])
    previous = " / ".join(prior) + " FY24 sales"
    focus = intent(previous, prior, [2024], metric="revenue", business_scope="consolidated",
                   formula="difference" if len(prior) > 1 else None)
    docs = [f"{t}_FY2024" for t in prior]
    ctx = ConversationPlanningContext(
        recent_users=[{"turn_id": "t1", "question": previous}], latest_focus=focus,
        latest_focus_turn_id="t1", prior_report_ids=docs,
    )
    reply = TurnResult(
        outcome="answered", answer="Prior result [E1]", route="financial_tools", disclosure_as_of=AS_OF,
        report_document_ids=docs, resolved_intent=focus,
        presentation={
            "as_of": AS_OF, "statements": ["Evidence [E1]"],
            "citations": {"E1": {
                "document_id": docs[0], "document_hash": "a" * 64, "publication_id": "snapshot",
                "chunk_id": "c", "spans": [{"block_id": "b", "start": 0, "end": 20}],
            }},
        },
    )
    now = intent(question, selected, [year], metric=metric, business_scope="consolidated",
                 history_source_turn_ids=["t1"])
    prop = receipt([(t, [year]) for t in selected], now, question)
    req = Request(question=question, as_of=AS_OF)
    return prop, req, ctx, [turn(1, previous, result=reply)], catalog


@pytest.mark.parametrize("text", [
    "只看 RIVER，这个金额同比增长率是多少？用同一份年报。",
    "Only RIVER, how much did it grow in percent over the previous year in that filing?",
])
def test_narrow_peer_growth_verifies_filing_and_metric(text):
    raw, req, ctx, turns, catalog = followup(text, ["PINE", "RIVER"], ["RIVER"], 2024)
    raw.research.excluded_tickers = ["PINE"]
    raw.intent.fact_years = [2024, 2023]
    fixed = reconcile_provenance(raw, req, ctx, catalog)
    assert fixed.research.excluded_tickers == []
    assert raw.research.excluded_tickers == ["PINE"]
    validate_conversation_plan(fixed, req, ctx, catalog, PipelineConfig())
    proposal = inherited_growth_proposal(fixed, req, ctx, catalog)
    assert proposal and proposal.tool.operation == "yoy"
    resolved = fixed.model_copy(update={"data": proposal})
    assigned = validate_delegation(resolved, req, ctx, catalog, prior_turns=turns)
    assert assigned and assigned.report_ids == ("RIVER_FY2024",) and assigned.strict_filing
    turns[0].result.report_document_ids.append("RIVER_FY2025")
    assert filing_scope(req, ctx, catalog, fixed.research, {"RIVER"}, turns) == ((), True)
    assert validate_delegation(resolved, req, ctx, catalog, prior_turns=turns) is None
    fixed.intent.metric = "net_income"
    assert inherited_growth_proposal(fixed, req, ctx, catalog) is None


@pytest.mark.parametrize("mode", ["new", "confirmed", "negated", "named", "unlinked"])
def test_do_not_erase_unsupported_or_explicit_exclusions(mode):
    q = {"named": "只看 RIVER，排除 PINE", "negated": "不要只看 RIVER"}.get(mode, "只看 RIVER")
    p, req, ctx, _, catalog = followup(q, ["PINE", "RIVER"], ["RIVER"], 2024)
    p.research.excluded_tickers = ["ELM" if mode == "new" else "PINE"]
    if mode == "confirmed":
        req.confirmed_context = {"excluded_tickers": ["PINE"]}
    if mode == "unlinked":
        p.intent.history_source_turn_ids = []
    fixed = reconcile_provenance(p, req, ctx, catalog)
    assert fixed.research.excluded_tickers == p.research.excluded_tickers
    if mode in {"new", "negated", "unlinked"}:
        with pytest.raises(PlanRejected, match="unsupported_exclusion"):
            validate_conversation_plan(fixed, req, ctx, catalog, PipelineConfig())


@pytest.mark.parametrize(("ask", "want"), [
    ("同比增速？也请给出两期原值。", True),
    ("Show both years' amounts and the growth rate.", True),
    ("营收增速是多少？别把金额再列一遍。", False),
    ("Show the percentage, do not show amounts.", False),
    ("只要增速", False),
    ("只看 A 的增速，列出两年金额。", True),
])
def test_visible_values_and_omission_faults(ask, want):
    assert requests_amounts(ask) == want
    task = comparison("yoy", "revenue", [("PINE", 2024), ("PINE", 2023)])
    facts = [fact("PINE", y, "revenue", v * 10**6).model_copy(update={"anchor": str(y)})
             for y, v in [(2024, 180), (2023, 120)]]
    raw = execute_tool(task, facts, CUTOFF)
    need = Need(id="change", source_quote=ask, description="Reported revenue change")
    ds = financial_deliveries(task, [need], "source", (), Catalog([]), CUTOFF)
    assert ("values" in ds[0].outputs) == want
    verified, status = scoped_receipt(ds, raw, "yoy")
    text = render_receipt(verified, show_yoy_amounts=want)
    assert ("180 百万" in text) == want and ("120 百万" in text) == want
    check_displayed_results(ds, verified, status, text, False)
    assert status == {"change": "complete"}
    for fragment in ["50.00%", "#2023", *(["120 百万", "180 百万"] if want else [])]:
        changed = dict(status)
        check_displayed_results(ds, verified, changed, text.replace(fragment, "missing"), False)
        assert changed["change"] == "partial"


@pytest.mark.parametrize("mode", [
    "both", "stale", "own", "excluded", "pending", "budget", "multiple", "no_link", "cutoff", "amendment",
])
def test_switch_compares_distinct_filings_only_with_authorized_history(mode):
    q = "换到 RIVER FY25，也调整了吗？比较变化方向。"
    if mode == "own":
        q += "只看自身同比。"
    p, req, ctx, turns, cat = followup(q, ["PINE"], ["RIVER"], 2025)
    p.research.limitations = ["按合并口径。", "上轮结果仅作为背景。"]
    cfg = PipelineConfig()
    prev = turns[0].result
    if mode == "stale":
        prev.presentation.citations["E1"].document_hash = "b" * 64
    elif mode == "cutoff":
        prev.disclosure_as_of = date(2025, 12, 31)
    elif mode == "amendment":
        original = cat.by_id["PINE_FY2024"]
        cat = Catalog([*cat.filings, original.model_copy(update={"id": "restatement", "form": "10-K/A"})])
    elif mode == "excluded":
        p.research.excluded_tickers = ["PINE"]
    elif mode == "pending":
        ctx.comparison_status = "missing"
    elif mode == "budget":
        cfg.max_groups_per_task = 1
    elif mode == "multiple":
        prev.presentation.citations["E2"] = prev.presentation.citations["E1"].model_copy(
            update={"document_id": "RIVER_FY2024"})
    elif mode == "no_link":
        p.intent.history_source_turn_ids.clear()
    fixed, audit = bind_research_scope(p, req, ctx, turns, cat, cfg)
    if mode != "both":
        assert fixed is p and not audit
        return
    jobs = prepare_searches(fixed.research, cat, cfg)
    assert {tuple(j["group"]) for j in jobs} == {("PINE", 2024), ("RIVER", 2025)}
    assert audit["cited_report"] == "PINE_FY2024"
    assert fixed.research.limitations == ["按合并口径。"]
    assert fixed.intent.fact_years == [2025, 2024]


@pytest.mark.parametrize("keep", [False, True])
def test_explanation_followup_does_not_repeat_a_previous_ranking(keep):
    q = "这份报告提到的费用属于当期吗？" + ("并排比较两家。" if keep else "")
    p, req, ctx, turns, cat = followup(q, ["PINE", "RIVER"], ["PINE", "RIVER"], 2024)
    p.research.needs.append(Need(id="old", source_quote=ctx.latest_focus.question, description="rank peers"))
    p.research.tasks[0].need_ids.append("old")
    fixed, audit = bind_research_scope(p, req, ctx, turns, cat, PipelineConfig())
    if keep:
        assert not audit and fixed is p
    else:
        assert fixed.intent.tickers == ["PINE"] and fixed.intent.metric is None
        assert audit["history_support_only_need_ids"] == ["old"]
        assert [t.need_ids for t in fixed.research.tasks] == [["n1"]]
        assert all(j["documents"] == ["PINE_FY2024"] for j in prepare_searches(fixed.research, cat, PipelineConfig()))



@pytest.mark.parametrize("variant", ["same", "metric", "scope", "years", "new_question", "unlinked"])
def test_bound_period_uses_unchanged_focus_and_its_user_lineage(variant):
    question = "Why did it change?" if variant != "new_question" else "Why in FY2023?"
    raw, req, ctx, _, catalog = followup(question, ["RIVER"], ["RIVER"], 2024)
    from finrag.agent.conversation_planning import PriorUserTurn

    ctx.recent_users.append(PriorUserTurn(turn_id="t2", question="Compare against FY25."))
    ctx.latest_focus_turn_id = "t2"
    ctx.latest_focus.history_source_turn_ids = [] if variant == "unlinked" else ["t1"]
    ctx.latest_focus.fact_years = [2024, 2025]
    raw.intent.fact_years = [2024, 2025]
    raw.research.companies[0].report_years = [2025, 2024]
    raw.research.temporal_scope.source = "confirmed_context"
    raw.research.temporal_scope.source_quote = ""
    if variant == "metric":
        raw.intent.metric = "cash"
    if variant == "scope":
        raw.intent.business_scope = "Services"
    if variant == "years":
        raw.intent.fact_years = [2023, 2024]
    fixed = reconcile_provenance(raw, req, ctx, catalog)
    if variant == "same":
        assert fixed.intent.history_source_turn_ids == ["t1", "t2"]
        assert fixed.research.temporal_scope.source_quote == "[2024,2025]"
        validate_conversation_plan(fixed, req, ctx, catalog, PipelineConfig())
    else:
        assert not fixed.research.temporal_scope.source_quote


def test_shared_user_phrase_respects_per_need_issuer_ownership():
    question = "PINE and RIVER FY2024 revenue?"
    call = comparison("lookup", "revenue", [("PINE", 2024), ("RIVER", 2024)])
    catalog = Catalog([filing(t, 2024) for t in ("PINE", "RIVER")])
    needs = [Need(id=k, description=k, source_quote=question) for k in ("first", "second")]
    assignments = financial_deliveries(call, needs, "source", (), catalog, CUTOFF,
                                       owners={"first": {"RIVER"}, "second": {"PINE"}})
    assert [[t.ticker for t in need.targets] for need in assignments] == [["RIVER"], ["PINE"]]


def test_saved_group_outlives_window_but_not_a_change_of_members():
    from finrag.agent.state import SavedComparison

    raw, req, ctx, _, catalog = followup("Return to that baseline.", ["RIVER"], ["RIVER"], 2024)
    members = ["Consumer", "Logistics"]
    ctx.comparison_status = "available"
    ctx.comparison = SavedComparison(confirmed_in_turn_id="past", basis={
        "ticker": "RIVER", "base_fiscal_year": 2024, "presentation": "reported",
        "metric": "revenue", "business_members": members, "business_scope": " + ".join(members),
    })
    raw.intent.comparison_source_turn_id = "past"
    raw.intent.business_scope = None
    raw.intent.history_source_turn_ids = []
    fixed = reconcile_provenance(raw, req, ctx, catalog)
    assert fixed.intent.business_members == members
    assert fixed.intent.business_scope == " + ".join(members)
    raw.intent.business_members = ["Logistics", "Cloud"]
    with pytest.raises(PlanRejected, match="saved_comparison_scope_lost"):
        reconcile_provenance(raw, req, ctx, catalog)


@pytest.mark.parametrize(("request_text", "activate"), [
    ("RIVER 新产品的费用，给我并排列出。", True),
    ("RIVER costs, show them side by side.", True),
    ("只看 RIVER，给我并排列出。", False),
    ("RIVER FY24 和 FY25，给我并排列出。", False),
    ("RIVER costs, do not compare.", False),
    ("RIVER 与 PINE，给我并排列出。", False),
])
def test_missing_comparison_peer_uses_published_history(request_text, activate):
    from finrag.agent.conversation_planning import prior_comparison_peer

    raw, req, ctx, _, cat = followup(request_text, ["PINE"], ["RIVER"], 2025)
    assert prior_comparison_peer(req, ctx, cat) == ("PINE" if activate else None)
    if activate:
        with pytest.raises(PlanRejected, match="comparison_peer_not_covered"):
            validate_conversation_plan(raw, req, ctx, cat, PipelineConfig())
        ctx.prior_report_ids = []
        assert prior_comparison_peer(req, ctx, cat) is None


def test_annual_cutoff_never_substitutes_a_prior_period_or_blocks_comparatives():
    from finrag.financial.publication_lookup import unavailable_annual_lookup

    cat = Catalog([filing("ELM", 2021, "2022-01-25"), filing("ELM", 2023, "2024-02-01")])
    req = Request(question="ELM FY2022 合并营收是多少？", as_of="2023-12-31")
    assert unavailable_annual_lookup(req, cat) == ("ELM", 2022, "revenue", 2021)
    assert unavailable_annual_lookup(req.model_copy(update={"as_of": date(2024, 2, 1)}), cat) is None
    for q in ["ELM FY2022 合并营收和 FY2021 的差额？", "ELM FY2022 合并营收及未来预测？",
              "ELM FY2021 合并收入是多少？", "FY22 revenue?"]:
        assert unavailable_annual_lookup(req.model_copy(update={"question": q}), cat) is None


@pytest.mark.parametrize("members", [[" Direct Sales "], ["retail"], [""], ["direct", "direct"], ["A", "B"]])
def test_single_scope_duplicate_is_lossless_only(members):
    from pydantic import ValidationError

    from finrag.agent.state import ResolvedIntent

    request = {"question": "How did the channel change?", "tickers": ["EXAMPLE"],
               "business_scope": "direct sales", "business_members": members}
    if members == [" Direct Sales "]:
        assert ResolvedIntent.model_validate(request).business_members == []
    elif members == ["A", "B"]:
        assert ResolvedIntent.model_validate(request).business_members == members
    else:
        with pytest.raises(ValidationError):
            ResolvedIntent.model_validate(request)
    assert request["business_members"] == members
