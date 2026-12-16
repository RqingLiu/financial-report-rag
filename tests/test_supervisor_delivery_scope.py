"""Split responsibility, anchored comparisons and evidence-scoped explanations."""

import json
from types import SimpleNamespace

import pytest
from test_supervisor_memory import AS_OF, proposal, work_for

from finrag.agent.conversation_planning import research_writer_plan
from finrag.agent.planner import PlanRejected
from finrag.answering.generation import generate_answer
from finrag.financial import workflow
from finrag.financial.explanation import focus_findings


def split_reply(pure=False):
    first = "ACME FY2024 合并营收是多少？"
    question = first if pure else first + "保修期有什么限制？"
    raw = proposal(question)
    raw["intent"].update(metric="revenue", business_scope="consolidated")
    plan = raw["research"]
    raw["execution"].update(metric_quote="合并营收", values_for=["amount"])
    raw["data"] = {
        "need_ids": ["amount"],
        "research_depends_on_data": False,
        "tool": {
            "operation": "lookup",
            "metric": "revenue",
            "targets": [{"ticker": "ACME", "year": 2024}],
        },
    }
    if pure:
        plan["needs"], plan["tasks"] = [], []
    else:
        plan["needs"][0]["source_quote"] = "保修期有什么限制？"
    plan["needs"].append(
        {"id": "amount", "description": "Consolidated revenue", "source_quote": first}
    )
    return question, raw


@pytest.mark.parametrize("pure", [True, False])
def test_disjoint_coverage_and_standby(tmp_path, monkeypatch, pure):
    q, reply = split_reply(pure)
    work, calls = work_for(tmp_path, monkeypatch, q, replies=[reply])
    update, delegation, audit = workflow.propose_tasks(work, work.prepared.request)
    assert [call[0] for call in calls] == ["supervisor_planning"]
    assert audit["standby_data_needs"] == ["amount"]
    assert delegation.need_ids == ("amount",)
    if pure:
        assert delegation.research is None
    else:
        assert [task.need_ids for task in delegation.research.plan.tasks] == [["n"]]
    backup = update["supervisor_resolution"].research
    assert {k for t in backup.tasks for k in t.need_ids} == {n.id for n in backup.needs}
    assert all(t.tickers == ["ACME"] for t in backup.tasks)


@pytest.mark.parametrize(
    "fault", ["omitted", "unbound", "wrong_company", "wrong_year", "wrong_metric", "dependency"]
)
def test_data_cannot_hide_missing_research_or_bad_scope(tmp_path, monkeypatch, fault):
    q, reply = split_reply()
    plan = reply["research"]
    tool = reply["data"]["tool"]
    if fault == "omitted":
        plan["tasks"] = []
    elif fault == "unbound":
        plan["needs"][-1]["source_quote"] = "not in this turn"
    elif fault == "wrong_company":
        tool["targets"][0]["ticker"] = "OTHER"
    elif fault == "wrong_year":
        tool["targets"][0]["year"] = 2021
    elif fault == "wrong_metric":
        tool["metric"] = "net_income"
    else:
        plan["tasks"][0]["depends_on"] = ["standby_0"]
    recovery = proposal(q)
    recovery.pop("execution")
    recovery.pop("data")
    work, calls = work_for(tmp_path, monkeypatch, q, replies=[reply, recovery])
    _, assignment, event = workflow.propose_tasks(work, work.prepared.request)
    assert assignment is None
    assert event["rejection_code"]
    assert len(calls) == 2


def write_targets(tmp_path, monkeypatch, replies, *, evidence="Return rate 4%"):
    q = "ACME FY2024 退货率和续订率分别多少？"
    reply = proposal(q)
    plan = reply["research"]
    plan["needs"] = [
        {"id": k, "description": name, "source_quote": q}
        for k, name in [("r", "Return rate"), ("s", "Subscription retention")]
    ]
    plan["tasks"][0]["need_ids"] = ["r", "s"]
    work, _ = work_for(tmp_path, monkeypatch, q, replies=[reply])
    update, _, _ = workflow.propose_tasks(work, work.prepared.request)
    projection = research_writer_plan(
        update["supervisor_resolution"], work.prepared.request, work.prepared.planning_context
    )
    assert [n["target"] for n in projection["needs"]] == ["Return rate", "Subscription retention"]

    def generate(messages, **kwargs):
        assert "limitations 必须为 []" in messages[0]["content"]
        return {"answer": json.dumps(replies.pop(0)), "finish_reason": "stop"}

    return generate_answer(
        {
            "inputs": {
                "original_question": q,
                "as_of": str(AS_OF),
                "reading_context": "",
                "confirmed_context": {},
            },
            "plan": plan,
            "runtime_evidence": [{"citation": "E1", "text": evidence}],
        },
        SimpleNamespace(generate=generate),
        research_view=True,
        writer_plan=projection,
    )


def test_one_table_preserves_two_distinct_needs(tmp_path, monkeypatch):
    body = "|退货率|续订率|\n|---|---|\n|4%[E1]|83%[E1]|"
    item = {"need_ids": ["r", "s"], "status": "supported", "answer": body, "citations": ["E1"]}
    result = write_targets(
        tmp_path,
        monkeypatch,
        [{"sections": [item]}],
        evidence="Return rate 4%, subscription retention 83%",
    )
    assert result["answer"].count(body) == 1
    assert [s["need_id"] for s in result["structured_answer"]["sections"]] == ["r", "s"]


def test_preserve_real_gap_and_reject_unbound_appendix(tmp_path, monkeypatch):
    items = [
        {"need_ids": ["r"], "status": "supported", "answer": "退货率 4%[E1]", "citations": ["E1"]},
        {
            "need_ids": ["s"],
            "status": "missing",
            "answer": "无法计算。",
            "citations": [],
            "missing_evidence": ["缺少同口径的分母"],
        },
    ]
    with pytest.raises(PlanRejected, match="unbound_shared_limitations"):
        write_targets(
            tmp_path,
            monkeypatch,
            [{"sections": items, "limitations": ["未列用户未要求的地区明细"]}] * 2,
        )
    monkeypatch.undo()
    result = write_targets(tmp_path, monkeypatch, [{"sections": items}])
    assert "缺少同口径的分母" in result["answer"]


@pytest.mark.parametrize("other", ["and", "&"])
def test_combined_scope_is_not_a_component_explanation(other):
    group = f"Storage {other} Networking"
    direct = "Storage 增长主要由销量带动[E1]。"
    wider = f"{group} 的营收增长主要由路由器带动[E2]。"
    sources = {
        "E1": {"text": "Storage grew on volumes."},
        "E2": {"text": f"{group} | 904\nGrowth in {group} was driven by routers."},
    }

    def run(q, lines, focus="drivers"):
        return focus_findings(q, lines, sources, focus=focus)

    q = "Storage 的增长原因？"
    assert run(q, [direct, wider]) == [direct]
    assert run(q, [wider]) == [wider]
    factor = f"服务增长主要由 {group} 带动[E2]。"
    assert run(q, [direct, factor]) == [direct, factor]
    assert run("StorageBox 增长原因？", [direct, wider]) == [direct, wider]
    assert run(group + " 增长原因？", [direct, wider]) == [direct, wider]
    assert run(q, [direct, wider], "full") == [direct, wider]
    assert run(q, [direct, "但" + wider]) == [direct, "但" + wider]
    sources["E2"]["text"] = f"Growth in {group} was driven by routers."
    assert run(q, [direct, wider]) == [direct, wider]


def test_supervisor_prompt_matches_its_contract(tmp_path, monkeypatch):
    from finrag.agent.conversation_planning import CONVERSATION_PROMPT

    q, reply = split_reply()
    work, _ = work_for(tmp_path, monkeypatch, q, replies=[reply])
    _, delegation, _ = workflow.propose_tasks(work, work.prepared.request)
    assert delegation
    stages = [s for s in work.trace.data["stages"] if s["name"] == "llm_call"]
    assert len(stages) == 1
    text = stages[0]["inputs"]["messages"][0]["content"]
    for conflict in ("三个字段。上面的计划", "每个need必须被tasks.need_ids覆盖", "计算/季度/预测工具未开放",
                     "retrieve时companies/needs/tasks均非空"):
        assert conflict in CONVERSATION_PROMPT and conflict not in text
    assert "research、data、execution" in text
    assert "只描述交给 Data 的数字" in text
    assert "只安排 Research 取证" in text
    assert "source_mention" in text and "history_source_turn_ids" in text


@pytest.mark.parametrize("mode", [
    "accept", "negative", "ambiguous", "extra_field", "fabricated", "numeric_topic", "swapped",
    "duplicate", "missing", "wrong_id", "cancel", "exhausted",
])
def test_mixed_scope_review_binds_only_the_proposed_needs(tmp_path, monkeypatch, mode):
    from finrag.agent.policy import PolicyStop
    q, reply = split_reply()
    reply["intent"]["business_scope"] = "Warranty period"
    decision = {"owner": "research", "subject_quote": "保修期", "numeric_ids": ["amount"], "research_ids": ["n"]}
    changes = {
        "negative": {"owner": "numeric"}, "ambiguous": {"owner": "ambiguous"},
        "extra_field": {"metric": "other"}, "fabricated": {"subject_quote": "repairs"},
        "numeric_topic": {"subject_quote": "营收"},
        "swapped": {"numeric_ids": ["n"], "research_ids": ["amount"]},
        "duplicate": {"research_ids": ["n", "n"]}, "missing": {"numeric_ids": []},
        "wrong_id": {"research_ids": ["other"]},
    }
    decision.update(changes.get(mode, {}))
    work, calls = work_for(tmp_path, monkeypatch, q, replies=[reply, decision])
    if mode in {"cancel", "exhausted"}:
        if mode == "cancel":
            work.control.cancelled = lambda: True
        else:
            work.control.repair("planner")
        with pytest.raises(PolicyStop):
            workflow.propose_tasks(work, work.prepared.request)
        assert len(calls) <= 1
        return
    update, delegation, audit = workflow.propose_tasks(work, work.prepared.request)
    assert [x[0] for x in calls] == ["supervisor_planning", "supervisor_scope_review"]
    assert calls[-1][1]["question"] == q
    assert calls[-1][1]["research"] == {"n": "保修期有什么限制？"}
    assert audit["repairs"] == work.control.repairs["planner"] == 1
    resolved = update["supervisor_resolution"]
    if mode == "accept":
        assert delegation and delegation.need_ids == ("amount",)
        assert delegation.task.targets[0].year == 2024
        assert resolved.intent.business_scope == "consolidated"
        assert [n.id for n in delegation.research.plan.needs] == ["n"]
        assert audit["assignment_source"] == "scope_review"
        assert audit["original_rejection"] == "unsupported_business_scope"
    else:
        assert delegation is None and audit["assignment_source"] == "none"
        assert resolved.intent.business_scope == "Warranty period"
        assert {n for task in resolved.research.tasks for n in task.need_ids} == {"amount", "n"}


@pytest.mark.parametrize("problem", ["product", "segment", "date", "entity", "metric", "history", "overlap"])
def test_conflicting_numeric_request_is_not_a_scope_repair(tmp_path, monkeypatch, problem):
    q, reply = split_reply()
    reply["intent"]["business_scope"] = "Warranty period"
    if problem in {"product", "segment"}:
        name = "产品" if problem == "product" else "分部"
        q = q.replace("合并", name)
        reply["research"]["needs"][1]["source_quote"] = q.split("？")[0] + "？"
        reply["execution"]["metric_quote"] = "营收"
    elif problem == "overlap":
        reply["research"]["needs"][0]["source_quote"] = q
    elif problem == "history":
        reply["intent"]["history_source_turn_ids"] = ["unrelated"]
    elif problem == "metric":
        reply["data"]["tool"]["metric"] = "gross_profit"
    else:
        reply["data"]["tool"]["targets"][0].update({"ticker": "OTHER"} if problem == "entity" else {"year": 2020})
    recovery = proposal(q)
    recovery.pop("execution")
    recovery.pop("data")
    work, calls = work_for(tmp_path, monkeypatch, q, replies=[reply, recovery])
    _, assignment, _ = workflow.propose_tasks(work, work.prepared.request)
    assert assignment is None and "supervisor_scope_review" not in [a[0] for a in calls]


@pytest.mark.parametrize("reason", ["wrong_edge", "uncovered"])
@pytest.mark.parametrize("action", ["repair", "repeated", "wrong_company", "decline", "second_repair"])
def test_assignment_repair_preserves_worker_capability_without_third_attempt(tmp_path, monkeypatch, reason, action):
    from copy import deepcopy

    q, valid = split_reply()
    first = deepcopy(valid)
    if reason == "wrong_edge":
        first["research"]["tasks"][0]["depends_on"] = ["amount"]
    else:
        first["research"]["tasks"] = []
    second = valid
    if action == "repeated":
        second = first
    elif action == "wrong_company":
        second["data"]["tool"]["targets"][0]["ticker"] = "OTHER"
    elif action == "decline":
        second = proposal(q)
    elif action == "second_repair":
        second["intent"]["business_scope"] = "Returns"
    work, calls = work_for(tmp_path, monkeypatch, q, replies=[first, second])
    update, delegation, audit = workflow.propose_tasks(work, work.prepared.request)
    assert [c[0] for c in calls] == ["supervisor_planning", "supervisor_assignment_repair"]
    assert calls[0][1]["request"] == calls[1][1]["request"]
    assert calls[0][1]["response_contract"] == calls[1][1]["response_contract"]
    assert work.control.repairs["planner"] == 1
    if action == "repair":
        assert audit["assignment_source"] == "assignment_repair" and audit["repairs"] == 1
        assert delegation.need_ids == ("amount",)
        assert [n.id for n in delegation.research.plan.needs] == ["n"]
    else:
        assert delegation is None
        if action in {"repeated", "wrong_company"}:
            assert update["result"].error_code == "financial_plan_rejected"
        else:
            assert audit["assignment_source"] == "none"


def history_assignment(question, metric="revenue", operation="average"):
    from test_supervisor_memory import turn

    from finrag.agent.state import TurnResult

    previous = turn(1, "ACME FY2024 annual filing, use FY2022 through FY2024.")
    previous.result = TurnResult(
        outcome="answered", answer="Prior financial calculation", route="financial_tools",
        prompt_id="decimal-v1", disclosure_as_of=AS_OF, report_document_ids=["original"],
        resolved_intent={
            "question": previous.input.raw_message, "tickers": ["ACME"],
            "fact_years": [2022, 2023, 2024], "business_scope": "consolidated",
            "metric": metric, "formula": operation,
        },
    )
    raw = proposal(question, anchor=previous.id)
    raw["intent"].update(metric=metric, formula=operation, fact_years=[2023, 2024],
                         business_scope="consolidated")
    raw["research"].update(
        tasks=[], period_basis="fact_fy",
        needs=[{"id": "n", "description": "Recompute for the selected years", "source_quote": question}],
        temporal_scope={"analysis_period": "FY2023–FY2024", "source": "user_question",
                        "source_quote": question, "rationale": "User narrowed the range."},
    )
    raw["data"] = {
        "need_ids": ["n"], "research_depends_on_data": False,
        "tool": {"metric": metric, "operation": operation,
                 "targets": [{"ticker": "ACME", "year": y} for y in (2024, 2023)]},
    }
    return previous, raw


@pytest.mark.parametrize(("question", "metric", "operation"), [
    ("Using that filing, recompute the mean for FY2023 and FY2024.", "revenue", "average"),
    ("同一份年报，只看 FY23、FY24，重新算平均值。", "net_income", "average"),
    ("From that filing, give the difference in USD for FY2024 versus FY2023.", "gross_profit", "difference"),
    ("还是那两年 FY23 和 FY24，用同一份财报给我增长率。", "operating_cash_flow", "yoy"),
])
@pytest.mark.parametrize("repair", [False, True])
def test_standby_uses_same_history_as_dispatch(tmp_path, monkeypatch, question, metric, operation, repair):
    from copy import deepcopy

    prior, reply = history_assignment(question, metric, operation)
    invalid = deepcopy(reply)
    invalid["data"] = None
    work, calls = work_for(tmp_path, monkeypatch, question, [prior], [invalid, reply] if repair else [reply, invalid])
    _, assignment, audit = workflow.propose_tasks(work, work.prepared.request)
    assert assignment and assignment.strict_filing and assignment.report_ids == ("original",)
    assert assignment.task.operation == operation
    assert assignment.deliveries[0].outputs == ("result",)
    assert audit["standby_data_needs"] == ["n"]
    assert len(calls) == 1 + int(repair)
    assert "Prior financial calculation" not in json.dumps(calls)


@pytest.mark.parametrize("fault", ["none", "unlinked", "wrong_version", "previous_only", "wrong_year"])
def test_same_filing_checks_survive_repair_and_cache(tmp_path, monkeypatch, fault):
    from copy import deepcopy

    question = "Use that filing. Recalculate the average for FY2023 and FY2024."
    prior, reply = history_assignment(question)
    if fault == "unlinked":
        reply["intent"]["history_source_turn_ids"] = []
    elif fault == "wrong_version":
        reply["execution"]["filings"] = [
            {"ticker": "ACME", "report_fy": 2024, "version": "amended", "quote": "that filing"},
        ]
    elif fault == "previous_only":
        reply["research"]["needs"][0]["source_quote"] = prior.input.raw_message
    elif fault == "wrong_year":
        reply["data"]["tool"]["targets"][1]["year"] = 2022
    work, calls = work_for(tmp_path, monkeypatch, question, [prior], [reply, deepcopy(reply)])
    _, assignment, audit = workflow.propose_tasks(work, work.prepared.request)
    if fault == "none":
        assert assignment.report_ids == ("original",) and audit["filing_origin_turn_id"] == prior.id
        assert len(calls) == 1
        prior.result.report_document_ids = ["revision"]
        _, recalculated, audit = workflow.propose_tasks(work, work.prepared.request)
        assert recalculated.report_ids == ("revision",)
        assert len(calls) == 1 and audit["cache_hit"]
    else:
        assert assignment is None and len(calls) <= 2


@pytest.mark.parametrize("mode", ["original", "amended", "conflict", "wrong_evidence", "no_origin", "unbound_company"])
def test_research_only_pins_history_before_and_after_retrieval(tmp_path, monkeypatch, mode):
    from finrag.agent.scope import SourceConstraint
    from finrag.agent.state import TurnResult

    question = "In that filing, how is warranty expense recognized?"
    if mode == "no_origin":
        question = "For ACME, " + question
    prior, _ = history_assignment(question)
    doc = "revision" if mode == "amended" else "original"
    prior.result.report_document_ids = [doc]
    reply = proposal(question, anchor=None if mode in {"no_origin", "unbound_company"} else prior.id)
    reply["research"]["temporal_scope"].update(source_quote="that filing")
    if mode == "conflict":
        reply["execution"]["filings"] = [
            {"ticker": "ACME", "report_fy": 2024, "version": "amended", "quote": "that filing"},
        ]
    work, _ = work_for(tmp_path, monkeypatch, question, [prior], [reply, reply])
    runtime = SimpleNamespace(context=work)
    state = workflow.plan_node({}, runtime)
    if mode == "unbound_company":
        assert state["result"].error_code == "financial_plan_rejected" and not state["result"].answer
        return
    if mode in {"no_origin", "conflict"}:
        assert state["supervisor_resolution"].research.action == "clarify"
        return
    assert state["plan"].report_document_ids == (doc,) and state["plan"].strict_filing

    def research(work, prepared, *args, **kwargs):
        plan = prepared.supervisor_resolution.research
        constraint = SourceConstraint.resolve(prepared.request, work.catalog, plan.companies)
        assert constraint.document_ids == (doc,)
        source = "revision" if mode == "wrong_evidence" else doc
        filing = work.catalog.by_id[source]
        work.trace.data["runtime_evidence"] = [
            {**filing.model_dump(), "document_id": source, "citation": "E1"}
        ]
        return TurnResult(outcome="answered", answer="Test [E1]", report_document_ids=[doc])

    monkeypatch.setattr(workflow, "run_research", research)
    answer = workflow.research_node(state, runtime)["research"]
    if mode == "wrong_evidence":
        assert not answer.answer and not work.trace.data["runtime_evidence"]
    else:
        assert answer.answer == "Test [E1]"


@pytest.mark.parametrize("kind", ["data", "research"])
@pytest.mark.parametrize("fault", ["valid", "invented", "unlinked"])
def test_structured_edition_reference(tmp_path, monkeypatch, kind, fault):
    quote = "Stick with the publication we were looking at"
    objective = ("recompute the mean for FY2023 and FY2024" if kind == "data"
                 else "explain ACME warranty recognition")
    question = f"{quote} and {objective}."
    prior, reply = history_assignment(question)
    prior.result.report_document_ids = ["revision"]
    if kind == "research":
        reply = proposal(question, anchor=prior.id)
        reply["research"]["temporal_scope"].update(source_quote=quote)
    if fault == "unlinked":
        reply["intent"]["history_source_turn_ids"] = []
    reply["execution"]["prior_filing_quote"] = quote if fault != "invented" else "Previously chosen source"
    work, _ = work_for(tmp_path, monkeypatch, question, [prior], [reply, reply])
    state = workflow.plan_node({}, SimpleNamespace(context=work))
    if fault == "valid":
        assert state["plan"].report_document_ids == ("revision",)
        assert state["plan"].strict_filing
        assert (state["plan"].financial is not None) == (kind == "data")
    else:
        assert ("result" in state and not state["result"].answer
                or state["supervisor_resolution"].research.action == "clarify")


def test_current_filing_antecedent_and_cutoff(tmp_path, monkeypatch):
    from datetime import date

    from finrag.financial.delivery import filing_scope
    from finrag.financial.supervisor_skill import SupervisorProposal

    question = "ACME FY2024 10-K/A. In this filing, how is warranty expense recognized?"
    prior, _ = history_assignment(question)
    work, _ = work_for(tmp_path, monkeypatch, question, [prior])
    plan = SupervisorProposal.model_validate(proposal(question)).research
    req, context = work.prepared.request, work.prepared.planning_context
    assert filing_scope(req, context, work.catalog, plan, {"ACME"}, []) == (("revision",), True)
    cutoff = req.model_copy(update={"question": "Same source, please.", "as_of": date(2025, 3, 9)})
    assert filing_scope(
        cutoff, context, work.catalog, plan, {"ACME"}, [prior], prior_filing_quote="Same source",
    ) == ((), True)


def test_numeric_heading_is_bound_to_literal_user_span(tmp_path, monkeypatch):
    from finrag.financial.supervisor_skill import shared_metric_context

    tail = "FY2024 versus FY2023"
    work, _ = work_for(tmp_path, monkeypatch, tail)
    for heading, valid in [
        ("ACME consolidated revenue. ", True),
        ("ACME 净利润。", False),
        ("ACME product revenue. ", False),
        ("ACME revenue and net income. ", False),
        ("ACME excluding revenue. ", False),
        ("ACME revenue. " + tail, False),
    ]:
        assert shared_metric_context(heading + tail, tail, "revenue", {"ACME"}, work.catalog, AS_OF) is valid
    assert not shared_metric_context("ACME 营收。" + tail, tail, "revenue", {"OTHER"}, work.catalog, AS_OF)


def test_annual_anchors_do_not_convert_dates_or_unsupported_windows():
    from finrag.financial.supervisor_skill import comparison_years, recent_year_count

    assert comparison_years("Show 2021 versus 2022", {2023}) == {2021, 2022}
    assert comparison_years("看 2022 比 2021", {2023}) == {2021, 2022}
    for phrase in ["2022-10-03", "2024 and 2023", "2021 to 2022-03-03", "$2021 vs 2022", "2020 vs 2020"]:
        assert not comparison_years(phrase, {2023})
    assert recent_year_count("most recent four fiscal years") == 4
    assert recent_year_count("近五个财年") == 5
    assert recent_year_count("最近 5 个月") is None


def test_exclusions_are_not_alternative_metrics():
    from finrag.financial.delivery import requested_metrics
    from finrag.financial.supervisor_skill import supports_metric

    assert requested_metrics("合并营收，不要算净利率。") == {"revenue"}
    assert requested_metrics("net income, not gross margin") == {"net_income"}
    assert requested_metrics("营收和毛利率") == {"revenue", "gross_margin"}
    assert requested_metrics("别算净利润") == set()
    assert supports_metric("net_income", "合并净利")
    assert not supports_metric("net_income", "净利率")
    assert not supports_metric("net_income", "净利息")


def test_repeated_cutoff_cannot_override_or_hide_conditions():
    from finrag.agent.conversation_cutoff import confirms_existing_date

    phrase = "站在 2026 年 3 月 1 日"
    assert confirms_existing_date(phrase + "，核对年报", phrase, AS_OF)
    assert not confirms_existing_date("不要" + phrase, phrase, AS_OF)
    assert not confirms_existing_date(phrase + "，或 2025-03-01", phrase, AS_OF)


def test_rejected_standby_retains_specific_validation_reason(tmp_path, monkeypatch):
    q, raw = split_reply(pure=True)
    raw["data"]["tool"]["targets"][0]["year"] = 2020
    work, _ = work_for(tmp_path, monkeypatch, q, replies=[raw, raw])
    _, delegated, audit = workflow.propose_tasks(work, work.prepared.request)
    assert delegated is None
    assert audit["initial_data_rejection"] == audit["recovery_data_rejection"] == "unverified_issuer_or_fact_year"
