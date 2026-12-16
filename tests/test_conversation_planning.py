"""Contract regressions for one-call conversation planning, using provider-free receipts."""

import json

import pytest
from test_agent_graph import setup_receipts
from test_planning import filing, plan

from finrag.agent import nodes
from finrag.agent.comparison_memory import validated_definition
from finrag.agent.conversation import prepare_research_turn
from finrag.agent.conversation_planning import (
    ConversationPlan,
    ConversationPlanningContext,
    RetainedResult,
    can_reconsider_clarification,
    clarification_plan,
    link_comparison_layout,
    narrow_current_need,
    plan_conversation_request,
    prune_history_delivery,
    reconcile_provenance,
    validate_conversation_plan,
)
from finrag.agent.planner import (
    Catalog,
    PipelineConfig,
    PlanCacheMiss,
    PlanRejected,
    Request,
    plan_request,
)
from finrag.agent.runner import execute
from finrag.agent.state import Conversation, ConversationTurn, ResolvedIntent, TurnResult
from finrag.serving.config import ServingConfig

AS_OF = "2026-10-11"


def conversation(*, saved=True):
    return Conversation(
        id="example",
        owner_id="owner",
        created_at="fixture",
        default_as_of=AS_OF,
        comparison_baseline={
            "confirmed_in_turn_id": "t1",
            "basis": {
                "ticker": "ORBIT",
                "metric": "Gross profit",
                "business_scope": "Robotics",
                "base_fiscal_year": 2023,
                "presentation": "restated",
            },
        }
        if saved
        else None,
    )


def turn(sequence, question, *, cid="example", result=None, interaction="message"):
    return ConversationTurn(
        id=f"t{sequence}",
        conversation_id=cid,
        sequence=sequence,
        started_at="fixture",
        status="completed" if result else "running",
        input={
            "client_key": f"k{sequence}",
            "expected_revision": sequence - 1,
            "raw_message": question,
            "interaction": interaction,
        },
        result=result,
    )


def delivered(focus, *, answer="Prior response. ANCHOR FY2023 is incidental.", outcome="answered"):
    return TurnResult(outcome=outcome, answer=answer, resolved_intent=focus)


def intent(question, tickers, years, **more):
    return ResolvedIntent(question=question, tickers=tickers, fact_years=years, **more)


def receipt(scope, focus, quote, *, temporal_quote=None, temporal_source="user_question", kept=()):
    countries = [s[0] for s in scope]
    research = plan(
        countries,
        companies=[{"ticker": t, "report_years": years, "source_mention": t} for t, years in scope],
        needs=[{"id": "n1", "description": focus.question, "source_quote": quote}],
        temporal_scope={
            "analysis_period": "Requested company fact year",
            "source": temporal_source,
            "source_quote": temporal_quote or quote,
            "rationale": "From visible user request or selected conversation context",
        },
    )
    return ConversationPlan(intent=focus, research=research, retained_result_ids=list(kept))


@pytest.mark.parametrize(
    ("question", "boundary", "expected"),
    [
        ("那主要是直销还是经销？", "shared", True),
        ("Was that a licensing or a distribution arrangement?", "shared", True),
        ("那主要是直销还是经销，也放上上轮结果？", "shared", False),
        ("Is that distribution, and can you show the old numbers?", "shared", False),
        ("那主要是直销还是经销？再给金额。", "shared", False),
        ("那主要是直销还是经销？", "separate_task", False),
        ("那主要是直销还是经销？", "reading_context", False),
        ("那主要是直销还是经销？", "unknown_history", False),
        ("那主要是直销还是经销？", "confirmed_basis", False),
        ("那主要是直销还是经销？", "other_period", False),
    ],
)
def test_history_delivery_pruning_preserves_queries_and_explicit_followups(question, boundary, expected):
    old = "ORBIT FY2024 的客户集中度怎么样？"
    original = intent(old, ["ORBIT"], [2024])
    prepared = prepare_research_turn(
        conversation(saved=False), turn(2, question), [turn(1, old, result=delivered(original))],
    )
    request, context = prepared.request, prepared.planning_context
    focus = intent(question, ["ORBIT"], [2024], history_source_turn_ids=["t1"])
    candidate = receipt(
        [("ORBIT", [2024])], focus, question, temporal_quote=old, temporal_source="reading_context",
    )
    task, = candidate.research.tasks
    candidate.research.needs.append(candidate.research.needs[0].model_copy(
        update={"id": "history", "description": "Previous customer concentration result", "source_quote": old}
    ))
    task.need_ids.append("history")
    if boundary == "separate_task":
        candidate.research.tasks = [
            task.model_copy(update={"need_ids": ["n1"]}),
            task.model_copy(update={"id": "only_history", "need_ids": ["history"]}),
        ]
    elif boundary == "reading_context":
        request = request.model_copy(update={"reading_context": old})
    elif boundary == "unknown_history":
        candidate.research.needs[1].source_quote = "An unsupported prior quote"
    elif boundary == "confirmed_basis":
        context = context.model_copy(update={"explicit_comparison_patch": True})
    elif boundary == "other_period":
        candidate.intent.fact_years = [2023]
    catalog, config = Catalog([filing("ORBIT", 2024)]), PipelineConfig()
    result, removed = prune_history_delivery(candidate, request, context, catalog, config)
    if not expected:
        assert not removed and result is candidate
        return
    assert removed == ["history"]
    assert narrow_current_need(result, request, context).id == "n1"
    assert result.intent == candidate.intent
    assert result.research.companies == candidate.research.companies
    assert [need.id for need in result.research.needs] == ["n1"]
    assert result.research.tasks[0].model_dump(exclude={"need_ids"}) == task.model_dump(exclude={"need_ids"})
    assert result.research.tasks[0].need_ids == ["n1"] and task.need_ids == ["n1", "history"]
    assert validate_conversation_plan(result, request, context, catalog, config) is result


@pytest.mark.parametrize("change", [
    "valid", "comparison", "other_year", "added_result", "unowned_quote", "repeated_quote",
    "depends", "background", "other_ticker", "pinned_history", "default_dates", "unknown_anchor",
])
def test_writer_handoff_separates_source_reports_and_history_from_delivery(change):
    from finrag.agent.conversation_planning import research_writer_plan
    from finrag.answering.generation import generate_answer

    old = "ORBIT FY2022 的客户分类是按所在地吗？"
    question = "那经销商也一样吗？" + ("也列出历史结果。" if change == "added_result" else "")
    prior = intent(old, ["ORBIT"], [2022])
    prepared = prepare_research_turn(
        conversation(saved=False), turn(2, question), [turn(1, old, result=delivered(prior))],
    )
    request, context = prepared.request, prepared.planning_context
    focus = intent(question, ["ORBIT"], [2022], history_source_turn_ids=["t1"])
    resolved = receipt(
        [("ORBIT", [2022, 2023])], focus, "经销商也一样吗", temporal_source="reading_context", temporal_quote=old,
    )
    plan = resolved.research
    plan.needs.append(plan.needs[0].model_copy(update={
        "id": "basis", "description": "Retrieve all annual trends and changes in rates", "source_quote": old,
    }))
    plan.tasks[0].need_ids.append("basis")
    if change == "comparison":
        context.explicit_comparison_patch = True
    elif change == "other_year":
        resolved.intent.fact_years = [2023]
    elif change == "unowned_quote":
        plan.needs[-1].source_quote = "invented history"
    elif change == "repeated_quote":
        plan.needs[-1].source_quote = plan.needs[0].source_quote
    elif change == "depends":
        plan.tasks[0].depends_on = ["prior"]
    elif change == "background":
        request = request.model_copy(update={"reading_context": old})
    elif change == "other_ticker":
        resolved.intent.tickers = ["OTHER"]
    elif change == "unknown_anchor":
        resolved.intent.history_source_turn_ids = ["another-turn"]
    elif change == "pinned_history":
        context.required_history_turn_id = "t1"
    elif change == "default_dates":
        plan.temporal_scope.source = "catalog_default"
    original = plan.model_dump(mode="json")
    projected = research_writer_plan(resolved, request, context)
    if change != "valid":
        assert projected is None
        return
    assert projected["reference_questions"] == [old]
    assert projected["fact_years"] == [2022] and projected["source_reports"] == {"ORBIT": [2022, 2023]}
    assert [n["role"] for n in projected["needs"]] == ["request", "context"]
    evidence = [{"citation": "E1", "text": "Customer location. Distributors are excluded."}]
    data = {
        "plan": original, "runtime_evidence": evidence,
        "inputs": {"original_question": question, "as_of": AS_OF, "reading_context": "", "confirmed_context": {}},
        "conversation_resolution": resolved.model_dump(mode="json", include={"intent"}),
    }

    class Writer:
        def generate(self, messages, **kwargs):
            payload = json.loads(messages[1]["content"])
            assert payload["evidence"] == evidence and payload["plan"] == projected
            assert "Retrieve all annual trends" not in messages[1]["content"]
            return {"finish_reason": "stop", "answer": json.dumps({
                "sections": [
                    {"need_ids": [k], "answer": text, "status": status, "missing_evidence": gaps, "citations": ["E1"]}
                    for k, text, status, gaps in [
                        ("n1", "经销商不在统计范围内[E1]。", "partial", ["经销商适用的口径"]),
                        ("basis", "客户按所在地分类[E1]。", "supported", []),
                    ]
                ], "limitations": [],
            })}

    result = generate_answer(data, Writer(), research_view=True, writer_plan=projected)
    assert result["presentation_audit"]["delivery_plan"] == projected
    assert result["structured_answer"]["sections"][0]["status"] == "partial"
    assert "经销商适用的口径" in result["answer"]
    assert plan.model_dump(mode="json") == original and "tasks" in original
    with pytest.raises(PlanRejected, match="writer_plan_mismatch"):
        generate_answer(data, Writer(), research_view=True, writer_plan={**projected, "needs": projected["needs"][:1]})


@pytest.mark.parametrize(("extra", "is_layout"), [
    ("show them side by side", True),
    ("show their gross margins side by side", False),
])
def test_comparison_layout_reuses_scoped_tasks_but_cannot_repair_a_new_metric(extra, is_layout):
    question = f"Find ORBIT and AXIS FY2024 revenue, {extra}."
    request = Request(question=question, as_of=AS_OF)
    focus = intent(question, ["ORBIT", "AXIS"], [2024])
    candidate = receipt([("ORBIT", [2024]), ("AXIS", [2024])], focus, question)
    task = candidate.research.tasks[0]
    candidate.research.tasks = [
        task.model_copy(update={"id": "t1", "tickers": ["ORBIT"]}),
        task.model_copy(update={"id": "t2", "tickers": ["AXIS"]}),
    ]
    candidate.research.needs.append(candidate.research.needs[0].model_copy(
        update={"id": "n2", "source_quote": extra}
    ))
    result = link_comparison_layout(candidate, request)
    if not is_layout:
        assert result is None
        return
    repaired, need_id = result
    assert need_id == "n2"
    assert [t.need_ids for t in repaired.research.tasks] == [["n1", "n2"], ["n1", "n2"]]
    assert [t.dense_queries for t in repaired.research.tasks] == [
        t.dense_queries for t in candidate.research.tasks
    ]
    assert [t.need_ids for t in candidate.research.tasks] == [["n1"], ["n1"]]


def test_conversation_cache_probe_only_uses_a_valid_exact_planning_receipt(tmp_path):
    question = "What does ORBIT FY2024 disclose about exports?"
    prepared = prepare_research_turn(conversation(saved=False), turn(1, question), [])
    catalog = Catalog([filing("ORBIT", 2024)])
    reply = receipt(
        [("ORBIT", [2024])], intent(question, ["ORBIT"], [2024]), question,
    )
    reply.research.as_of = prepared.request.as_of
    request, context = prepared.request, prepared.planning_context

    class Model:
        def generate(self, messages, **kwargs):
            return {"answer": reply.model_dump_json(), "finish_reason": "stop"}

    with pytest.raises(PlanCacheMiss):
        plan_conversation_request(request, context, catalog, PipelineConfig(), None, tmp_path, cache_only=True)
    expected, _ = plan_conversation_request(request, context, catalog, PipelineConfig(), Model(), tmp_path)
    cached, event = plan_conversation_request(
        request, context, catalog, PipelineConfig(), None, tmp_path, cache_only=True,
    )
    assert cached == expected and event["cached"]
    with pytest.raises(PlanCacheMiss):
        plan_conversation_request(
            request.model_copy(update={"question": f"{question} Explain the material risks."}),
            context, catalog, PipelineConfig(), None, tmp_path, cache_only=True,
        )


@pytest.mark.parametrize(
    ("ticker", "metric", "followup"),
    [
        ("NORTH", "Inventory", "换成千美元看看"),
        ("MINT", "Net sales", "Express the previous result in billions."),
        ("HELIX", "Cash flow", "把刚说的数字用十亿美元表示"),
    ],
)
def test_ordinary_followup_only_exposes_recent_focus(ticker, metric, followup):
    c = conversation()
    focus = intent(f"{ticker} FY2025 {metric}", [ticker], [2025], metric=metric)
    prior = turn(9, focus.question, result=delivered(focus))
    foreign = turn(10, "Other session", cid="foreign", result=delivered(focus))
    upcoming = turn(13, "Future", result=delivered(focus))
    prepared = prepare_research_turn(c, turn(12, followup), [foreign, upcoming, prior])
    ctx = prepared.planning_context
    assert ctx.latest_focus == focus
    assert ctx.latest_focus_turn_id == prior.id
    assert [p.turn_id for p in ctx.recent_users] == [prior.id]
    data = ctx.model_dump_json()
    assert all(s not in data for s in ("ANCHOR", "Robotics", "Future", "Other session"))
    assert ctx.comparison_status == "inactive" and ctx.comparison is None
    switched = prepare_research_turn(c, turn(12, followup, interaction="topic_switch"), [prior])
    assert switched.planning_context.latest_focus is None
    assert not switched.planning_context.recent_users


@pytest.mark.parametrize(
    "question",
    [
        "以先前约定的基线为参照，差多少？",
        "How far are we above the benchmark we agreed on?",
        "用事先设定的参照对比，变化多少？",
    ],
)
def test_saved_comparison_binding_and_missing_state(question):
    current = turn(10, question)
    catalog = Catalog([filing("ORBIT", 2024), filing("VISTA", 2024)])
    p = prepare_research_turn(conversation(), current, [])
    resolved = intent(
        "ORBIT FY2024 vs FY2023 restated gross profit",
        ["ORBIT"],
        [2023, 2024],
        comparison_source_turn_id="t1",
        metric="Gross profit",
        business_scope="Robotics",
    )
    response = receipt([("ORBIT", [2024])], resolved, question)
    assert validate_conversation_plan(
        response, p.request, p.planning_context, catalog, PipelineConfig()
    )
    absent = prepare_research_turn(conversation(saved=False), current, [])
    assert absent.planning_context.comparison_status == "missing"
    with pytest.raises(PlanRejected, match="saved_comparison_requires_clarification"):
        validate_conversation_plan(
            response, absent.request, absent.planning_context, catalog, PipelineConfig()
        )
    response.intent.comparison_source_turn_id = "unknown"
    with pytest.raises(PlanRejected, match="invalid_comparison_source"):
        validate_conversation_plan(
            response, p.request, p.planning_context, catalog, PipelineConfig()
        )


def test_history_is_provenance_without_forcing_old_company_year_or_exclusion():
    c = conversation()
    old = intent("STONE FY2023 and RIVER FY2025", ["STONE", "RIVER"], [2023, 2025])
    history = [turn(1, "STONE FY2023 年报；不要 MINT", result=delivered(old))]
    question = "改看 RIVER 财年2025 的现金流"
    p = prepare_research_turn(c, turn(2, question), history)
    catalog = Catalog([filing("STONE", 2023), filing("RIVER", 2025), filing("MINT", 2025)])
    response = receipt([("RIVER", [2025])], intent(question, ["RIVER"], [2025]), question)
    cfg = PipelineConfig()
    assert validate_conversation_plan(response, p.request, p.planning_context, catalog, cfg)
    response.intent.fact_years = [2023]
    with pytest.raises(PlanRejected, match="explicit_fact_year_lost"):
        validate_conversation_plan(response, p.request, p.planning_context, catalog, cfg)

    inherited = "该项换成百万美元"
    p = prepare_research_turn(c, turn(2, inherited), history)
    response = receipt(
        [("RIVER", [2025])],
        intent(inherited, ["RIVER"], [2025], history_source_turn_ids=["t1"]),
        inherited,
        temporal_source="reading_context",
        temporal_quote="FY2025",
    )
    assert validate_conversation_plan(response, p.request, p.planning_context, catalog, cfg)
    response.intent.history_source_turn_ids = []
    with pytest.raises(PlanRejected, match="unrequested_company"):
        validate_conversation_plan(response, p.request, p.planning_context, catalog, cfg)


def test_validated_retention_is_separate_from_new_search_and_respects_cutoff_and_filings():
    c = conversation()
    question = "保留 COPPER FY2024 年报的库存行，并加上 QUARTZ FY2025 年报的库存"
    result = RetainedResult(
        result_id="checked-row",
        source_document_id="COPPER_FY2024",
        ticker="COPPER",
        metric="inventory",
        business_scope="consolidated",
        fact_year=2024,
    )
    p = prepare_research_turn(c, turn(2, question), [], eligible_results=[result])
    response = receipt(
        [("QUARTZ", [2025])],
        intent(question, ["COPPER", "QUARTZ"], [2024, 2025]),
        question,
        kept=["checked-row"],
    )
    catalog = Catalog([filing("COPPER", 2024), filing("QUARTZ", 2025)])
    cfg = PipelineConfig()
    assert validate_conversation_plan(response, p.request, p.planning_context, catalog, cfg)
    assert response.research.tasks[0].tickers == ["QUARTZ"]
    without_retention = response.model_copy(update={"retained_result_ids": []}, deep=True)
    with pytest.raises(PlanRejected, match="intent_company_not_covered"):
        validate_conversation_plan(without_retention, p.request, p.planning_context, catalog, cfg)
    without_retention.intent.tickers = ["QUARTZ"]
    with pytest.raises(PlanRejected, match="explicit_company_lost"):
        validate_conversation_plan(without_retention, p.request, p.planning_context, catalog, cfg)
    with pytest.raises(PlanRejected, match="unavailable_retained_result"):
        validate_conversation_plan(
            response.model_copy(update={"retained_result_ids": ["unknown"]}),
            p.request,
            p.planning_context,
            catalog,
            cfg,
        )
    newer = Catalog([filing("COPPER", 2024, day="2027-01-01"), filing("QUARTZ", 2025)])
    with pytest.raises(PlanRejected, match="retained_result_out_of_scope"):
        validate_conversation_plan(response, p.request, p.planning_context, newer, cfg)


@pytest.mark.parametrize(
    ("mention", "focus_tickers", "history_id", "current", "confirmed", "bind"),
    [
        ("QUILL", ["QUILL"], "t1", "FY2025 operating income?", None, True),
        ("Quill Technologies", ["QUILL"], "t1", "FY2025 operating income?", None, True),
        ("FY2025", ["QUILL"], "t1", "FY2025 operating income?", None, True),
        ("QUILL", ["QUILL", "STONE"], "t1", "FY2025 operating income?", None, False),
        ("QUILL", ["STONE"], "t1", "FY2025 operating income?", None, False),
        ("QUILL", ["QUILL"], "foreign-turn", "FY2025 operating income?", None, False),
        ("QUILL", ["QUILL"], "t1", "STONE FY2025 operating income?", None, False),
        (
            "QUILL",
            ["QUILL"],
            "t1",
            "FY2025 operating income?",
            {"excluded_tickers": ["QUILL"]},
            False,
        ),
    ],
)
def test_issuer_alias_needs_its_own_eligible_history_source(
    mention, focus_tickers, history_id, current, confirmed, bind
):
    previous_text = "Only use FY2025"
    latest = delivered(intent("Prior comparison", focus_tickers, [2025]))
    p = prepare_research_turn(
        conversation(),
        turn(3, current),
        [turn(1, previous_text, result=latest), turn(2, "Use millions", result=latest)],
    )
    request = Request(question=current, as_of=AS_OF, confirmed_context=confirmed)
    catalog = Catalog(
        [filing("QUILL", 2025), filing("STONE", 2025)],
        [{"ticker": "QUILL", "name": "Quill Technologies"}],
    )
    response = receipt(
        [("QUILL", [2025])],
        intent(current, ["QUILL"], [2025], history_source_turn_ids=[history_id]),
        current,
        temporal_source="reading_context",
        temporal_quote=previous_text,
    )
    response.research.companies[0].source_mention = mention
    resolved = reconcile_provenance(response, request, p.planning_context, catalog)
    if bind:
        assert resolved.intent.history_source_turn_ids == ["t1", "t2"]
        assert resolved.research.companies[0].source_mention == "QUILL"
        assert validate_conversation_plan(
            resolved, request, p.planning_context, catalog, PipelineConfig()
        )
    else:
        assert resolved.intent.history_source_turn_ids == [history_id]
        with pytest.raises(PlanRejected):
            validate_conversation_plan(
                resolved, request, p.planning_context, catalog, PipelineConfig()
            )


@pytest.mark.parametrize("focus", [False, True])
def test_research_graph_uses_one_planning_call_for_intent_and_tasks(monkeypatch, tmp_path, focus):
    _, store, answer_model = setup_receipts(monkeypatch, tmp_path)
    monkeypatch.setattr(nodes, "plan_request", plan_request)
    previous = turn(
        4, "ACME FY2025 revenue", result=delivered(intent("ACME FY2025 revenue", ["ACME"], [2025]))
    )
    text = "What was that in millions?"
    c = conversation()
    c.default_as_of = "2026-11-08"
    p = prepare_research_turn(c, turn(5, text), [previous])
    response = receipt(
        [("ACME", [2025])],
        intent(
            "ACME FY2025 revenue in millions",
            ["ACME"],
            [2025],
            history_source_turn_ids=[previous.id],
            unit="USD million",
        ),
        text,
        temporal_source="reading_context",
        temporal_quote="FY2025",
    )
    response.research.as_of = p.request.as_of

    class Model(answer_model):
        def generate(self, messages, **kwargs):
            if kwargs["purpose"] == "query_planning":
                self.messages.append(messages)
                payload = json.loads(messages[1]["content"])
                assert ("找表、获取比较基数" in messages[0]["content"]) is focus
                assert payload["request"]["question"] == text
                assert payload["conversation"]["comparison"] is None
                assert all("ANCHOR" not in msg["content"] for msg in messages)
                assert "Plan" in payload["response_contract"]["$defs"]
                return {"answer": response.model_dump_json(), "finish_reason": "stop"}
            return super().generate(messages, **kwargs)

    model = Model()
    trace = execute(
        p.request, ServingConfig(conversation_focus=focus), store, model, None,
        conversation_planning=p.planning_context,
    )
    assert trace["agent"]["outcome"] == "answered"
    assert trace["conversation_resolution"]["intent"]["unit"] == "USD million"
    assert len(model.messages) == 2  # one plan and one answer
    generation = trace["generation"]
    assert generation["answer"].startswith("### n1") is not focus
    assert generation["prompt_version"].endswith("-conclusion-first") is focus
    assert ("先给本轮结论" in model.messages[1][0]["content"]) is focus
    assert json.loads(model.messages[1][1]["content"])["resolved_intent"]["metric"] is None

    supervisor_model = Model()
    scoped = execute(
        p.request, ServingConfig(conversation_focus=focus), store, supervisor_model, None,
        conversation_planning=p.planning_context, supervisor_resolution=response,
    )
    assert scoped["agent"]["outcome"] == "answered"
    assert supervisor_model.messages == [model.messages[-1]]
    assert scoped["generation"]["prompt_version"] == trace["generation"]["prompt_version"]
    for key in ("structured_answer", "raw_json_answer"):
        assert scoped["generation"][key] == trace["generation"][key]
    # Only the UI rendering changes. A bare amount still needs the fiscal year and unit.
    assert scoped["generation"]["answer"] == "**ACME FY2025 revenue in millions**\n\nRevenue 100 [E1]"
    assert scoped["generation"]["presentation_audit"]["display_order"] == ["n1"]


@pytest.mark.parametrize(
    ("mode", "expected", "calls"),
    [
        ("supported", "retrieve", 2),
        ("wrong_scope", "clarify", 2),
        ("still_ambiguous", "clarify", 2),
        ("malformed", "clarify", 2),
        ("pure_format", "clarify", 1),
        ("multiple_issuers", "clarify", 1),
    ],
)
def test_factual_clarification_keeps_safe_original_after_bounded_review(
    tmp_path, mode, expected, calls
):
    catalog = Catalog([filing("QUILL", 2025), filing("STONE", 2025)])
    tickers = ["QUILL", "STONE"] if mode == "multiple_issuers" else ["QUILL"]
    old = intent(
        "QUILL FY2025 supplies",
        tickers,
        [2025],
        business_scope="Supplies",
        metric="Sales",
    )
    question = (
        "Reformat the prior two items as a table, no new facts."
        if mode == "pure_format"
        else "How much of that is recurring?"
    )
    prepared = prepare_research_turn(
        conversation(),
        turn(2, question),
        [
            turn(1, old.question, result=delivered(old)),
        ],
    )
    request, context = prepared.request, prepared.planning_context
    ask = ["Which recurring component do you mean?"]
    first = clarification_plan(request, ask, "Component uncertain")
    first.intent = intent(
        question, tickers, [2025], history_source_turn_ids=["t1"], business_scope="Supplies"
    )
    scope = "Fabricated new scope" if mode == "wrong_scope" else "Supplies"
    replacement = receipt(
        [("QUILL", [2025])],
        intent(question, ["QUILL"], [2025], history_source_turn_ids=["t1"], business_scope=scope),
        question,
    )
    if mode == "still_ambiguous":
        replacement = first
    replies = iter(
        [
            first.model_dump_json(),
            "bad-json" if mode == "malformed" else replacement.model_dump_json(),
        ]
    )

    class Model:
        count = 0

        def generate(self, messages, **kwargs):
            self.count += 1
            if self.count == 2:
                assert "consider_independently_answerable_followup" in messages[-1]["content"]
            return {"answer": next(replies), "finish_reason": "stop"}

    model = Model()
    result, _ = plan_conversation_request(
        request, context, catalog, PipelineConfig(), model, tmp_path
    )
    assert result.research.action == expected and model.count == calls
    if expected == "clarify":
        assert result.research.clarification_questions == ask
        assert not result.research.tasks


@pytest.mark.parametrize(
    ("source", "years", "scope", "should_retry"),
    [
        ("t1", [2023], "Operations", True),
        ("unseen", [2023], "Operations", False),
        ("t1", [2021], "Operations", False),
        ("t1", [2023], "Products", False),
    ],
)
def test_clarification_review_uses_visible_history_without_widening_active_scope(
    source, years, scope, should_retry
):
    question = "How much of the change can we attribute to recurring factors?"
    focus = intent(
        "QUILL FY2023 and FY2024 operations",
        ["QUILL"],
        [2023, 2024],
        business_scope="Operations",
    )
    prepared = prepare_research_turn(
        conversation(saved=False),
        turn(3, question),
        [
            turn(1, focus.question, result=delivered(focus)),
            turn(2, "What drove the change?", result=delivered(focus)),
        ],
    )
    context = prepared.planning_context
    assert context.latest_focus_turn_id == "t2"
    first = clarification_plan(prepared.request, ["Which factors?"], "Scope uncertain")
    first.intent = intent(
        question, ["QUILL"], years, history_source_turn_ids=[source], business_scope=scope
    )
    assert can_reconsider_clarification(first, prepared.request, context) is should_retry


@pytest.mark.parametrize(
    ("metric", "reports", "error"),
    [
        ("operating profit", [2024], None),
        ("revenue", [2024], "comparison_definition_profit_metric_required"),
        ("operating profit", [2023], "comparison_definition_restatement_source_missing"),
    ],
)
def test_natural_comparison_needs_the_requested_metric_and_filing_vintage(metric, reports, error):
    old = intent("QUILL FY2024 Parts", ["QUILL"], [2024], business_scope="Parts")
    question = "How much profit did that make? Use FY2023 restated as the baseline."
    p = prepare_research_turn(
        conversation(), turn(2, question), [turn(1, old.question, result=delivered(old))]
    )
    result = receipt(
        [("QUILL", reports)],
        intent(
            question,
            ["QUILL"],
            [2023],
            history_source_turn_ids=["t1"],
            business_scope="Parts",
            metric=metric,
        ),
        question,
    )
    catalog = Catalog([filing("QUILL", 2023), filing("QUILL", 2024)])
    if error:
        with pytest.raises(PlanRejected, match=error):
            validated_definition(result, p.request, p.planning_context, catalog)
    else:
        baseline = validated_definition(result, p.request, p.planning_context, catalog)
        assert (baseline.ticker, baseline.base_fiscal_year, baseline.presentation) == (
            "QUILL",
            2023,
            "restated",
        )


def test_bounded_model_clarification_survives_invalid_date_quote(monkeypatch, tmp_path):
    _, store, _ = setup_receipts(monkeypatch, tmp_path)
    request = Request(question="那项呢？", as_of=AS_OF)
    questions = ["请确认要比较哪两家公司。"]
    response = clarification_plan(request, questions, "Ambiguous companies")
    response.research.temporal_scope.source = "user_question"
    response.research.temporal_scope.source_quote = "a date the user never supplied"

    class Model:
        def __init__(self):
            self.calls = 0

        def generate(self, messages, **kwargs):
            assert kwargs["purpose"] == "query_planning"
            self.calls += 1
            return {"answer": response.model_dump_json(), "finish_reason": "stop"}

    model = Model()
    trace = execute(
        request,
        ServingConfig(),
        store,
        model,
        None,
        conversation_planning=ConversationPlanningContext(),
    )
    assert trace["agent"]["outcome"] == "clarification_required"
    assert trace["plan"]["clarification_questions"] == questions
    assert trace["plan"]["temporal_scope"]["source"] == "clarification"
    assert model.calls == 1
    assert not trace.get("search_records")


@pytest.mark.parametrize(
    "text",
    [
        "不要再用之前约定的基准，这次看合并收入。",
        "Don't use the saved benchmark. Read the newest report.",
        "继续按上次口径，给我前一年的结果。",
    ],
)
def test_recent_comparison_or_negated_anchor_does_not_activate_saved_baseline(text):
    prepared = prepare_research_turn(conversation(), turn(3, text), [])
    assert prepared.planning_context.comparison_status == "inactive"
    assert prepared.planning_context.comparison is None


def test_report_year_is_separate_from_fact_year():
    text = "从 VISTA FY2025 年报取财年2024的重述指标"
    p = prepare_research_turn(conversation(), turn(1, text), [])
    catalog = Catalog([filing("VISTA", 2025)])
    resolved = intent(text, ["VISTA"], [2024])
    response = receipt([("VISTA", [2025])], resolved, text)
    assert validate_conversation_plan(
        response, p.request, p.planning_context, catalog, PipelineConfig()
    )


def test_missing_basis_clarifies_without_a_model_call(monkeypatch, tmp_path):
    _, store, _ = setup_receipts(monkeypatch, tmp_path)
    p = prepare_research_turn(
        conversation(saved=False), turn(5, "Compare that with the benchmark we agreed on."), []
    )

    class NoCalls:
        def generate(self, *args, **kwargs):
            raise AssertionError("Known missing comparison should not call a model")

    trace = execute(
        p.request,
        ServingConfig(),
        store,
        NoCalls(),
        None,
        conversation_planning=p.planning_context,
    )
    assert trace["agent"]["outcome"] == "clarification_required"
    assert trace["plan"]["clarification_questions"]
    assert [step["node"] for step in trace["agent"]["transitions"]] == ["catalog", "plan"]
    assert trace["agent"]["usage"]["model_calls"] == 0
