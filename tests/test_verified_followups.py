"""Offline checks on unrelated issuers, operations, citations and conversational turns."""

from types import SimpleNamespace as NS

import pytest
from test_financial_workers import explanation_fixture
from test_supervisor_history_scope import followup
from test_supervisor_memory import AS_OF, proposal, turn, work_for

from finrag.agent.conversation_planning import clarification_plan, reconcile_provenance
from finrag.agent.planner import Catalog, Request
from finrag.agent.presentation import joint_table_rows
from finrag.agent.state import TurnResult
from finrag.financial.delivery import compatible_output, filing_scope
from finrag.financial.explanation import review_explanation
from finrag.financial.research_scope import restore_peer_search
from finrag.financial.workflow import propose_tasks


@pytest.mark.parametrize("mode", ["review", "conflict", "keep", "amendment", "stop", "changed", "no_history"])
def test_missing_subject_review_is_bounded(tmp_path, monkeypatch, mode):
    previous = turn(1, "ACME FY2024 warranty expense")
    previous.result = TurnResult(
        outcome="answered", route="financial_tools", disclosure_as_of=AS_OF, answer="Previously delivered",
        report_document_ids=["original"], resolved_intent={
            "question": previous.input.raw_message, "tickers": ["ACME"], "fact_years": [2024],
        },
    )
    q = "In the same filing, how did warranty accruals change in FY2024?"
    first = clarification_plan(Request(question=q, as_of=AS_OF), ["Which issuer?"], "missing issuer")
    first = dict(first.model_dump(mode="json"), data=None, execution=proposal(q)["execution"])
    retry = proposal(q, anchor="t1")
    if mode == "conflict":
        retry["intent"]["fact_years"] = [2022]
    if mode == "keep":
        retry = first
    if mode == "changed":
        previous.result.disclosure_as_of = AS_OF.replace(year=2025)
    work, calls = work_for(tmp_path, monkeypatch, q, [] if mode == "no_history" else [previous], [first, retry])
    if mode != "amendment":
        work.catalog = Catalog([work.catalog.by_id["original"]])
    if mode == "stop":
        work.control.policy = work.control.policy.model_copy(update={"max_schema_repairs": 0})
    update, delegation, event = propose_tasks(work, work.prepared.request)
    assert delegation is None
    answer = update["supervisor_resolution"]
    assert len(calls) == (2 if mode in {"review", "conflict", "keep"} else 1)
    if mode == "review":
        assert answer.research.action == "retrieve"
        assert event["clarification_review"]["scope"]["reports"] == [("ACME", 2024)]
    else:
        assert answer.research.action == "clarify"


@pytest.mark.parametrize(("question", "allowed"), [
    ("Set aside the previous difference, calculate the percentage change", True),
    ("上次的增长额不看了，改算增长率", True),
    ("这次同时要差额和增长率", False),
    ("忽略成本，差额和增长率各是多少", False),
    ("差额先放下，新的差额和增长率都要", False),
])
def test_output_dimension_keeps_joint_requests(question, allowed):
    call = NS(annual_metric="operating_cash_flow", operation="yoy", targets=["a", "b"])
    assert compatible_output(call, question, NS(formula="yoy"), "source") is allowed


@pytest.mark.parametrize("mode", ["exact", "wrong_metric", "excluded", "new_release", "ambiguous"])
def test_restore_uncovered_peer_only_with_same_search_scope(mode):
    q = "Compare RIVER FY2025 with the prior amount."
    plan, req, ctx, turns, cat = followup(q, ["PINE"], ["RIVER"], 2025)
    plan.intent.tickers.append("PINE")
    plan.intent.fact_years.append(2024)
    prior = turns[0].result
    prior.search_queries = ["PINE sales FY2024"]
    if mode == "wrong_metric":
        plan.intent.metric = "gross_profit"
    if mode == "excluded":
        plan.research.excluded_tickers = ["PINE"]
    if mode == "new_release":
        prior.report_document_ids.append("withdrawn")
    if mode == "ambiguous":
        prior.search_queries.append("another task")
    result = restore_peer_search(plan, req, ctx, cat, turns)
    if mode == "exact":
        restored, _ = result
        assert restored.research.tasks[-1].tickers == ["PINE"]
        assert restored.research.tasks[-1].dense_queries == prior.search_queries
        assert len(plan.research.tasks) == 1
    else:
        assert result is None


@pytest.mark.parametrize("mode", ["same", "foreign", "stale", "other_period"])
def test_repeated_historical_reference_cannot_authorize_another_edition(mode):
    p, req, ctx, turns, cat = followup("Explain the policy.", ["RIVER"], ["RIVER"], 2024)
    prior = turns[0]
    prior.input.raw_message += " in the same filing"
    if mode == "stale":
        prior.result.presentation.citations["E1"].document_hash = "b" * 64
    if mode == "other_period":
        p.research.companies[0].report_years = [2025]
    ids, strict = filing_scope(req, ctx, cat, p.research, {"RIVER"}, turns,
                               prior_filing_quote="previous report" if mode == "foreign" else "the same filing")
    assert strict and bool(ids) == (mode == "same")


@pytest.mark.parametrize("mode", ["hint", "mismatch", "calculation"])
def test_search_translations_do_not_authorize_aggregation(mode):
    from finrag.agent.planner import PlanRejected

    q = "PINE FY24 的软件和支持服务有何风险？"
    plan, req, ctx, _, cat = followup(q, ["PINE"], ["PINE"], 2024)
    plan.intent.business_scope = None
    plan.intent.business_members = ["Software", "Support"]
    plan.research.tasks[0].keywords = ["Software risk", "Support services"]
    if mode == "mismatch":
        plan.research.tasks[0].keywords = ["Software"]
    if mode == "calculation":
        plan.intent.formula = "sum"
    if mode == "hint":
        assert not reconcile_provenance(plan, req, ctx, cat).intent.business_members
    else:
        with pytest.raises(PlanRejected, match="unbound_business_members"):
            reconcile_provenance(plan, req, ctx, cat)


def test_joint_table_keeps_all_or_none():
    statement = "Model X7: AB30 shipped; Model X7: AB50 pending.[E2]"
    source = {"E2": {"text": "X7 variants AB30 and AB50 are tracked together."}}
    rows = joint_table_rows([statement], 2, source)
    assert len(rows) == 2 and all("[E2]" in row for row in rows)
    for bad in ("X7 AB30", "X7 AB30. X7 AB50."):
        assert not joint_table_rows([statement], 2, {"E2": {"text": bad}})
    assert not joint_table_rows([statement.replace("AB50", "AB30")], 2, source)
    assert not joint_table_rows([statement], 3, source)


@pytest.mark.parametrize(("sentence", "delivered"), [
    ("Returns fell. [E1]", True), ("退货减少。[E1]", True),
    ("[E1]", False), (" **[E1]。", False), ("Returns fell.\n[E1]", False),
    ("退货减少。[E2]", False),
])
def test_terminal_citations_need_text_and_authorized_scope(sentence, delivered):
    handoff, draft = explanation_fixture("Returns?", sentence)
    evidence = [{"citation": "E1", "text": "Returns fell.", "document_id": "ORBIT_FY2025"}]
    accepted, missing, _, _ = review_explanation(handoff, draft, evidence)
    assert bool(accepted) == delivered and bool(missing) != delivered


def test_qualitative_recovery_is_extractive_only():
    handoff, draft = explanation_fixture("Explain reserves", "Invented claim; Processing costs fell[E1].")
    handoff.plan.tasks[0].keywords = ["returns reserve", "deferred costs"]
    source = "The returns reserve includes deferred processing costs."
    for text, ok in [(source, True), (source + " " + source, False), (source.replace("costs", "costs of $80"), False)]:
        row = {"citation": "E1", "text": text, "document_id": "ORBIT_FY2025"}
        out = review_explanation(handoff, draft, [row])[0]["why"]
        assert "Invented" not in out
        assert (source in out) == ok


@pytest.mark.parametrize("mode", ["complete", "short", "unlinked", "changed", "explicit_year"])
def test_catalog_default_only_for_unconstrained_company(mode):
    from finrag.agent.conversation_planning import inherited_peer_period

    q = "RIVER, show them side by side"
    raw, req, ctx, _, catalog = followup(q, ["PINE"], ["RIVER", "PINE"], 2024)
    ctx.recent_users[-1].verified_filings = [("PINE", 2024)]
    raw.research.temporal_scope.source = "catalog_default"
    raw.research.temporal_scope.source_quote = ""
    scopes = {c.ticker: c for c in raw.research.companies}
    if mode != "short":
        scopes["RIVER"].report_years = [2024, 2025]
    if mode == "unlinked":
        raw.intent.history_source_turn_ids = []
    if mode == "changed":
        scopes["PINE"].report_years = [2025]
    if mode == "explicit_year":
        req = req.model_copy(update={"question": "RIVER FY2025, show them side by side"})
    scope = inherited_peer_period(raw, req, ctx, catalog)
    if mode == "complete":
        assert scope.source == "reading_context" and scope.source_quote == "FY24"
    else:
        assert scope is None


@pytest.mark.parametrize("mode", ["matched", "different", "both"])
def test_qualitative_name_needs_exact_source_clause(mode):
    handoff, draft = explanation_fixture("Exposure?", "Made up ABC growth；Pricing changed.[E1]")
    handoff.plan.tasks[0].keywords = ["network division"]
    sentence = "The change primarily affected our ABC division."
    text = {"matched": sentence, "different": sentence.replace("ABC", "XYZ"),
            "both": sentence + " Another ABC division changed."}[mode]
    evidence = [{"citation": "E1", "text": text, "document_id": "ORBIT_FY2025"}]
    out = review_explanation(handoff, draft, evidence)[0]["why"]
    assert "Made up" not in out
    assert (sentence in out) == (mode == "matched")


@pytest.mark.parametrize("issue", [
    "none", "changed_issuer", "wrong_year", "duplicate_amount", "unrelated", "line_break",
    "injected_number", "duplicate_id", "changed_amount", "future", "untrusted", "already_present", "attribution",
])
def test_local_source_recovery_requires_unique_adjacent_evidence(issue):
    from dataclasses import replace

    line = "The increase in service warranty expenses in 2025 was due to repair labor."
    suffix = "Foreign exchange reduced costs by $22 million."
    if issue == "wrong_year":
        line = line.replace("2025", "2024")
    if issue == "unrelated":
        line = line.replace("service warranty expenses", "demand")
    if issue == "injected_number":
        line = line.replace("repair labor", "$45 million of labor")
    if issue == "changed_amount":
        suffix = suffix.replace("22", "28")
    text = line + ("\n" if issue == "line_break" else " ") + suffix
    if issue == "duplicate_amount":
        text += " Another segment reported $22 million."
    answer = "未经证实的推断；汇率换算金额为2200万美元[E1]。"
    if issue == "attribution":
        answer = "未经证实的推断；货币换算抵消了2200万美元[E1]。"
    if issue == "already_present":
        answer += f"“{line}”[E1]。"
    handoff, draft = explanation_fixture("Explain the change", answer)
    handoff.plan.tasks[0].keywords = ["service warranty expenses"]
    handoff = replace(handoff, recover_disclosure=issue != "untrusted")
    row = {"citation": "E1", "document_id": "ORBIT_FY2025", "fiscal_year": 2025, "text": text,
           "ticker": "OTHER" if issue == "changed_issuer" else "ORBIT",
           "filed_at": "2099-02-01" if issue == "future" else "2026-01-01"}
    accepted, _, _, audit = review_explanation(handoff, draft, [row] * (2 if issue == "duplicate_id" else 1))
    assert "未经证实" not in accepted.get("why", "")
    assert bool(audit.get("source_recoveries")) == (issue == "none")
    if issue in {"none", "already_present"}:
        assert accepted["why"].count(line) == 1
