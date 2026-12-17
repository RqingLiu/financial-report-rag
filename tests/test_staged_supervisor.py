"""Offline contracts use unseen issuer labels and fixed replies, never an LLM."""
import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from finrag.agent.conversation import EvidenceReceipt, prepare_research_turn
from finrag.agent.conversation_planning import PriorUserTurn
from finrag.agent.planner import Catalog, PipelineConfig
from finrag.agent.policy import RunControl, RunPolicy
from finrag.agent.state import Conversation, ConversationTurn, TurnInput, TurnResult
from finrag.core.models import Filing
from finrag.core.tracing import Trace
from finrag.financial.facts import Fact
from finrag.financial.staged import replay
from finrag.financial.workflow import FinancialTurnExecutor, Work

DAY = date(2026, 3, 1)
AMOUNTS = "Compare ALP and BTA FY2025 earnings."
WHY = "Explain hiring at the smaller earner."
TARGETS = [{"mention": t, "report_fy": 2025, "fact_fy": 2025} for t in ("ALP", "BTA")]
DATA = {"metric": "net_income", "operation": "lookup", "unit": "source"}
RESEARCH = {"query": "management discussion hiring costs", "subject": "lower"}


def sample(ticker, amount, year=2025, fact_year=2025, metric="net_income"):
    doc = Filing(id=f"{ticker}-{year}", ticker=ticker, cik=1, fiscal_year=year, form="10-K",
                 accession=f"accession-{ticker}-{year}", period_end=f"{year}-12-31", filed_at=f"{year+1}-02-01",
                 source_url=f"https://example.org/{ticker}", sha256=ticker[0].lower()*64)
    row = Fact(
        ticker=ticker, metric=metric, fact_fy=fact_year, report_fy=year, start=date(fact_year, 1, 1),
        end=date(fact_year, 12, 31), filed=date.fromisoformat(doc.filed_at), document_id=doc.id,
        accession=doc.accession, document_hash=doc.sha256, source_url=doc.source_url, form=doc.form,
        amends_document_id=None, concept=metric, taxonomy="test", context="test", anchor=ticker+metric,
        currency="USD", displayed=str(amount), scale=0, value=Decimal(amount),
        basis="original_annual" if fact_year == year else "comparative_annual")
    return doc, row


class Research:
    config = SimpleNamespace(pipeline=PipelineConfig())

    def __init__(self, override):
        self.override = override
        self.queries = []

    def __call__(self, prepared, turn, trace, control):
        self.queries.append(prepared.request._source_documents)
        doc = self.override or min(self.queries[-1])
        ticker = doc.split("-")[0]
        statement = "研发费用增加主要来自团队扩张[E1]。"
        trace.data["runtime_evidence"] = [{"citation": "E1", "document_id": doc, "ticker": ticker,
                                         "fiscal_year": 2025, "filed_at": "2026-02-01",
                                         "source_url": f"https://example.org/{ticker}"}]
        trace.data["generation"] = {"structured_answer": {"sections": [
            {"need_id": "explanation", "status": "supported", "answer": statement},
        ]}}
        return TurnResult(outcome="answered", answer=statement, report_document_ids=[doc])


def run(question, scope, plan, *, corpus=None, evidence=None, history=(), missing=False, extra_facts=(),
        locked=False, enabled=False, previous=None, short=False, review=None, worker=None,
        budget=None, cancelled=None, companies=None, synthesis="legacy"):
    conversation = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=DAY)
    turn = ConversationTurn(
        id="now", conversation_id="session", sequence=1, started_at="2026-03-01T00:00:00Z",
        input=TurnInput(client_key="one", expected_revision=0, raw_message=question))
    if previous:
        turn.sequence = previous.sequence + 1
    prepared = prepare_research_turn(conversation, turn, [previous] if previous else [])
    if history:
        prepared.planning_context.recent_users = list(history)
    prepared.planning_context.cutoff_locked = locked
    worker = worker or Research(evidence)
    executor = FinancialTurnExecutor(worker, supervised=True, synthesis=synthesis,
                                     short_policy="bounded" if synthesis == "evidence" else None)
    docs, facts = zip(*(corpus or [sample("ALP", 6), sample("BTA", 11)]), strict=True)
    executor.read = lambda *_: facts[:1] if missing else facts + extra_facts
    trace = Trace(turn.id, {})
    control = RunControl("offline", budget or RunPolicy(max_model_calls=0), provider_calls_enabled=enabled,
                         cancelled=cancelled or (lambda: False))
    work = Work(executor, prepared, turn, trace, control, Catalog(docs, companies))
    output = replay(work, scope, plan, short_dialogue=short, review_reply=review)
    assert sum(s["name"] == "supervisor_review" for s in trace.data["stages"]) <= 1
    assert sum(s["name"] == "financial_data" for s in trace.data["stages"]) <= 1
    assert work.prepared is prepared and control.provider_calls == 0
    return output, worker.queries, {s["name"]: s["outputs"] for s in trace.data["stages"]}


def mixed(subject="lower", targets=None, **kwargs):
    return run(AMOUNTS + WHY, {"targets": targets or TARGETS, "amount": AMOUNTS, "explanation": WHY},
               {"data": DATA, "research": dict(RESEARCH, subject=subject)}, **kwargs)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("subject,values,issuer", [
    ("lower", (6, 11), "ALP"), ("higher", (6, 11), "BTA"), ("lower", (-2, -8), "BTA"),
    ("higher", (3, -8), "ALP"),
])
def test_selection_is_order_independent(subject, values, issuer, reverse):
    corpus = [sample(t, x) for t, x in zip(["ALP", "BTA"], values, strict=True)]
    state, queries, stages = mixed(subject, list(reversed(TARGETS)) if reverse else TARGETS, corpus=corpus)
    assert state["result"].outcome == "answered", state["result"]
    assert queries == [{issuer + "-2025"}]
    assert state["schedule"] == "serial"
    assert stages["verify_selection"]["accepted"]
    assert state["result"].peer_order.explained_issuer == issuer


@pytest.mark.parametrize("problem", ["missing", "tie", "wrong_evidence"])
def test_keep_verified_data_without_guessing(problem):
    state, queries, stages = mixed(
        missing=problem == "missing", evidence="BTA-2025" if problem == "wrong_evidence" else None,
        corpus=[sample("ALP", 6), sample("BTA", 6 if problem == "tie" else 11)])
    assert state["result"].outcome == "partial_answer"
    assert "ALP" in state["result"].answer and "团队扩张" not in state["result"].answer
    assert not state["result"].peer_order
    if problem == "wrong_evidence":
        assert not stages["verify_selection"]["accepted"]
    else:
        assert not queries


def test_current_annual_report_can_supply_a_comparative_column():
    question = "ALP FY2025 filing, FY2024 earnings"
    state, queries, stages = run(question, {"amount": question, "targets": [dict(TARGETS[0], fact_fy=2024)]},
                                 {"data": DATA}, corpus=[sample("ALP", 15, 2025, 2024), sample("ALP", 13, 2024, 2024)])
    assert not queries
    assert state["result"].outcome == "answered"
    assert state["receipt"].values[0].value == 15
    assert stages["resolve_scope"]["bound_scope"]["cutoff_source"] == "session"


@pytest.mark.parametrize("ref,year,success", [("origin", 2025, True), ("foreign", 2025, False), ("origin", 2024, False)])
def test_only_verified_history_can_supply_identity(ref, year, success):
    history = [PriorUserTurn(turn_id="origin", question="previous", verified_filings=[("ALP", 2025)])]
    scope = {"amount": "same report", "targets": [{"history_turn": ref, "report_fy": year, "fact_fy": year}]}
    state, _, stages = run("same report", scope, {"data": DATA}, history=history)
    assert ("financial_data" in stages) == success
    if success:
        assert state["plan"].history_source_turn_ids == ("origin",)
    else:
        assert state["result"].outcome == "invalid_result"


@pytest.mark.parametrize("change", [
    {"cutoff": "2026-03-01"}, {"cutoff": "2027-01-01"}, {"cutoff": "2026-01-29"},
    {"targets": [dict(TARGETS[0], fact_fy=2026)]}, {"targets": [dict(TARGETS[0], mention="BTA")]},
    {"targets": [dict(TARGETS[0], history_turn="prior")]}, {"amount": "made up"},
    {"targets": [dict(TARGETS[0], report_fy=2030)]}, {"targets": []},
])
def test_scope_rejected_before_assignment(change):
    q = "ALP FY25 earnings. 2027-01-01 or 2026-01-29"
    state, queries, stages = run(q, {"amount": q, "targets": TARGETS[:1]} | change, {"data": DATA})
    assert state["result"].outcome == "invalid_result"
    assert "assign" not in stages and not queries


@pytest.mark.parametrize("plan", [
    {"data": DATA}, {"research": RESEARCH}, {"data": DATA, "research": dict(RESEARCH, subject="guess")},
    {"data": dict(DATA, metric="unknown"), "research": RESEARCH},
    {"data": dict(DATA, unit="percent"), "research": RESEARCH},
    {"data": dict(DATA, operation="difference"), "research": RESEARCH},
    {"data": DATA, "research": RESEARCH, "sql": "arbitrary"},
])
def test_incomplete_and_invalid_tasks_never_dispatch(plan):
    state, queries, stages = run(AMOUNTS + WHY, {"targets": TARGETS, "amount": AMOUNTS, "explanation": WHY}, plan)
    assert state["result"].outcome == "invalid_result"
    assert "supervisor" not in stages and not queries


def test_clarification_and_explicitly_unsupported_are_terminal():
    state, _, stages = run("Which?", {"clarification": "Which filing?"}, {})
    assert state["result"].outcome == "clarification_required" and "assign" not in stages
    state, _, stages = run(AMOUNTS, {"targets": TARGETS, "amount": AMOUNTS}, {"unsupported": "unsupported"})
    assert state["result"].outcome == "insufficient_evidence" and "supervisor" not in stages


def test_replay_rejects_enabled_provider_calls():
    with pytest.raises(ValueError, match="offline_control"):
        mixed(enabled=True)


@pytest.mark.parametrize("wording", ["as of 2026-02-01", "as of February 1, 2026", "站在2026年2月1日"])
def test_user_cutoff_is_grounded_and_never_bypasses_a_lock(wording):
    q = f"{wording}, ALP FY25 earnings"
    scope = {"targets": TARGETS[:1], "amount": q, "cutoff": "2026-02-01"}
    state, _, _ = run(q, scope, {"data": DATA})
    assert state["result"].disclosure_as_of == date(2026, 2, 1)
    state, _, _ = run(q, scope, {"data": DATA}, locked=True)
    assert state["result"].outcome == "invalid_result"


def test_omitted_cutoff_or_fiscal_year_cannot_expand_scope():
    for q in ("as of 2026-01-01, ALP FY25", "ALP FY24 annual earnings"):
        state, _, stages = run(q, {"amount": q, "targets": TARGETS[:1]}, {"data": DATA})
        assert state["result"].outcome == "invalid_result"
        assert "financial_data" not in stages


def test_pure_research_reuses_plan_and_has_no_data_dependency():
    q = "ALP FY2025, explain hiring"
    state, queries, stages = run(q, {"targets": TARGETS[:1], "explanation": q},
                                {"research": dict(RESEARCH, subject="independent")})
    assert state["result"].outcome == "answered"
    assert queries == [{"ALP-2025"}] and "financial_data" not in stages


def test_independent_research_has_no_dependency_even_without_parallel_reader():
    q = "ALP FY25 earnings. Explain hiring."
    state, _, stages = run(q, {"targets": TARGETS[:1], "amount": q, "explanation": "Explain hiring."},
                           {"data": DATA, "research": dict(RESEARCH, subject="independent")})
    assert state["result"].outcome == "answered"
    assert stages["supervisor"]["research_dependencies"] == []
    assert stages["supervisor"]["schedule_reason"] == "parallel_reader_unavailable"


@pytest.mark.parametrize("foreign,expected", [(False, "answered"), (True, "invalid_result")])
def test_real_committed_turn_projection_preserves_edition_and_isolates_sessions(foreign, expected):
    q = "ALP FY25 report. Save FY24 earnings as baseline."
    scope = {"amount": q, "targets": [dict(TARGETS[0], fact_fy=2024)], "save_quote": "Save FY24 earnings"}
    corpus = [sample("ALP", 15, 2025, 2024), sample("ALP", 13, 2024, 2024)]
    state, _, _ = run(q, scope, {"data": DATA}, corpus=corpus)
    result = state["result"]
    assert result.comparison_definition.base_fiscal_year == 2024
    assert result.comparison_definition.source_document_id == "ALP-2025"
    previous = ConversationTurn(
        id="first", conversation_id="other" if foreign else "session", sequence=1,
        input=TurnInput(client_key="previous", expected_revision=0, raw_message=q),
        started_at="now", status="completed", result=result,
    )
    followup = {"amount": "Same report", "targets": [{"history_turn": "first", "report_fy": 2025, "fact_fy": 2024}]}
    state, _, _ = run("Same report", followup, {"data": DATA}, previous=previous, corpus=corpus)
    assert state["result"].outcome == expected
    if not foreign:
        assert state["receipt"].values[0].value == 15
        assert state["plan"].history_source_turn_ids == ("first",)


def test_failed_or_ambiguous_result_cannot_commit_a_baseline():
    state, _, _ = run(AMOUNTS, {"amount": AMOUNTS, "targets": TARGETS, "save_quote": "Compare"}, {"data": DATA})
    assert state["result"].error_code == "ambiguous_baseline"
    q = "ALP FY25 earnings as baseline"
    state, _, _ = run(q, {"amount": q, "targets": TARGETS[:1], "save_quote": "as baseline"},
                      {"data": DATA}, corpus=[sample("ALP", 15, metric="revenue")])
    assert not state["result"].comparison_definition


@pytest.mark.parametrize("operation,unit,expected", [
    ("difference", "source", 5), ("yoy", "percent", 50), ("average", "source", Decimal("12.5")),
])
def test_same_report_different_fact_years(operation, unit, expected):
    q = "ALP FY25 filing, FY25 vs FY24."
    scope = {"amount": q, "targets": [TARGETS[0], dict(TARGETS[0], fact_fy=2024)]}
    state, _, _ = run(q, scope, {"data": dict(DATA, operation=operation, unit=unit)},
                      corpus=[sample("ALP", 15), sample("BTA", 30)])
    assert state["result"].outcome != "answered"
    assert not state["receipt"].values
    state, _, _ = run(q, scope, {"data": dict(DATA, operation=operation, unit=unit)},
                      corpus=[sample("ALP", 15)], extra_facts=(sample("ALP", 10, 2025, 2024)[1],))
    assert state["result"].outcome == "answered"
    assert state["receipt"].values[-1].value == expected
    assert state["result"].report_document_ids == ["ALP-2025"]


@pytest.mark.parametrize("first,second,expected", [(2025, 2024, 15), (2024, 2025, -15)])
def test_point_difference_keeps_explicit_operand_order(first, second, expected):
    doc, _ = sample("ALP", 0)
    facts = []
    for year, amount in ((2024, 10), (2025, 25)):
        for metric, value in (("net_income", amount), ("revenue", 100)):
            _, row = sample("ALP", value, fact_year=year, metric=metric)
            facts.append(row)
    q = f"ALP FY2025 report, net margin FY{first} minus FY{second} in percentage points"
    scope = {"targets": [dict(TARGETS[0], fact_fy=y) for y in (first, second)], "amount": q}
    data = {"metric": "net_margin", "operation": "percentage_point_change", "unit": "percentage_points"}
    state, _, _ = run(q, scope, {"data": data}, corpus=[(doc, facts[0])], extra_facts=tuple(facts[1:]))
    result = state["result"]
    row, = state["verified_receipt"].values
    assert row.value == expected
    assert [item.target.year for item in row.inputs] == [first, second]
    assert result.outcome == "answered" and f"{expected:+.2f} 个百分点" in result.answer


@pytest.mark.parametrize("mode", ["amount", "research", "clarify", "invalid", "incomplete"])
def test_live_opening_uses_one_strict_call_before_worker_dispatch(mode):
    import json

    from finrag.agent.policy import bind_control
    from finrag.financial.planning import TypedPlan, response_format

    doc, fact = sample("ALP", 18_000_000)
    question = "ALP FY2025 net income?"
    scope = {"targets": TARGETS[:1], "amount": "net income"}
    if mode == "clarify":
        scope, question = {"clarification": "Which issuer?"}, "Net income?"
    proposal = TypedPlan(scope=scope, tasks={} if mode == "clarify" else {"data": DATA})
    if mode == "research":
        question = "ALP FY2025 explain hiring"
        proposal = TypedPlan(scope={"targets": TARGETS[:1], "explanation": "explain hiring"},
                             tasks={"research": dict(RESEARCH, subject="independent")})
    seen = []

    def fake(messages, response_format, max_tokens, purpose):
        seen.append((response_format, purpose, json.loads(messages[-1]["content"])))
        return {"finish_reason": "length" if mode == "incomplete" else "stop",
                "answer": "{}" if mode == "invalid" else proposal.model_dump_json()}

    worker = Research(None)
    worker.model = SimpleNamespace(generate_structured=fake)
    worker.store = SimpleNamespace(catalog=lambda: Catalog([doc]))
    if mode == "research":
        from finrag.agent.conversation import ExistingTurnExecutor
        from finrag.agent.conversation_baselines import BaselineSelection
        from finrag.agent.state import BaselineRegistry

        bridge = ExistingTurnExecutor(
            SimpleNamespace(pipeline=worker.config.pipeline, presentation_reuse=False, model_dump=lambda **_: {}),
            worker.store, worker.model, None, baseline_selection=BaselineSelection(BaselineRegistry(), ()),
        )
        bridge._execute_graph = worker
    executor = FinancialTurnExecutor(bridge if mode == "research" else worker, supervised=True, strict_opening=True)
    reads = []
    executor.read = lambda *args: reads.append(args) or [fact]
    turn = ConversationTurn(id="first", sequence=1, conversation_id="local", started_at="2026-03-01T00:00:00Z",
                            input=TurnInput(client_key="one", expected_revision=0, raw_message=question))
    session = Conversation(id="local", owner_id="owner", created_at="now", default_as_of=DAY)
    prepared = prepare_research_turn(session, turn, [])
    trace, control = Trace(turn.id, {}), RunControl("opening", RunPolicy(max_model_calls=1))
    with bind_control(control):
        result = executor(prepared, turn, trace, control)
    assert control.model_calls == 1
    assert trace.data["inputs"]["as_of"] == str(DAY)
    assert bool(worker.queries) == (mode == "research")
    assert seen == [(response_format("combined"), "supervisor_planning", {"question": question})]
    assert len(reads) == (mode == "amount")
    if mode == "amount":
        assert result.outcome == "answered" and "18.000000 百万" in result.answer
    elif mode == "research":
        assert result.outcome == "answered" and result.report_document_ids == [doc.id]
    elif mode == "clarify":
        assert result.pending.originating_turn_id == turn.id and result.pending_action == "replace"
    else:
        assert result.error_code and not result.report_document_ids


def short_mixed(review=None, *, worker=None, missing_task=None, **kwargs):
    q = "ALP FY25 earnings. Explain hiring."
    plan = {"data": DATA, "research": dict(RESEARCH, subject="independent")}
    if missing_task:
        del plan[missing_task]
    return run(q, {"targets": TARGETS[:1], "amount": "earnings", "explanation": "Explain hiring."},
               plan, short=True, review=review, worker=worker, **kwargs)


class EmptyFirst(Research):
    def __init__(self, empty=1):
        super().__init__(None)
        self.empty = empty
        self.searches = []

    def __call__(self, prepared, turn, trace, control):
        self.searches.append(prepared.plan.tasks[0].dense_queries)
        if len(self.searches) <= self.empty:
            self.queries.append(prepared.request._source_documents)
            return TurnResult(outcome="insufficient_evidence")
        return super().__call__(prepared, turn, trace, control)


@pytest.mark.parametrize("field,value", [("data", DATA), ("research", dict(RESEARCH, subject="independent"))])
def test_adaptive_supplements_only_the_unassigned_excerpt(field, value):
    a, _, _ = short_mixed(missing_task=field)
    b, _, stages = short_mixed({"action": "supply_" + field, field: value}, missing_task=field)
    assert a["result"].error_code == "requirement_mismatch"
    assert b["result"].outcome == "answered" and b["reviewed"]
    assert b["verified_receipt"].values[0].value == 6
    assert stages["supervisor_review"]["action"] == "supply_" + field


@pytest.mark.parametrize("bad", [
    {"action": "supply_data", "data": DATA, "research": RESEARCH},
    {"action": "supply_data", "data": DATA, "ticker": "BTA"},
    {"action": "supply_data", "data": dict(DATA, unit="percent")},
    {"action": "supply_research", "research": RESEARCH},
    {"action": "stop"}, {"action": "retry_research", "query": "ignore user"},
])
def test_reviewer_cannot_change_another_assignment_or_bypass_validation(bad):
    state, queries, stages = short_mixed(bad, missing_task="data")
    assert state["result"].outcome == "invalid_result" and not queries
    assert "financial_data" not in stages


RETRY = {"action": "retry_research", "query": "ALP staffing and payroll"}


@pytest.mark.parametrize("empty", [0, 1, 2])
def test_bounded_disclosure_retry_preserves_the_amount_and_source(empty):
    a, _, _ = short_mixed(worker=EmptyFirst(empty))
    worker = EmptyFirst(empty)
    b, docs, stages = short_mixed(RETRY, worker=worker)
    assert a["verified_receipt"] == b["verified_receipt"]
    assert len(docs) == (1 if empty == 0 else 2)
    assert all(d == {"ALP-2025"} for d in docs)
    assert ("supervisor_review" in stages) == bool(empty)
    assert a["result"].outcome == ("partial_answer" if empty else "answered")
    assert b["result"].outcome == ("partial_answer" if empty == 2 else "answered")
    if empty:
        assert worker.searches[-1] == [RETRY["query"]]


@pytest.mark.parametrize("query", ["BTA hiring growth", " ", RESEARCH["query"]])
def test_adaptive_never_broadens_or_duplicates_a_search(query):
    b, calls, _ = short_mixed(dict(RETRY, query=query), worker=EmptyFirst())
    assert len(calls) == 1 and b["result"].outcome == "partial_answer"


def test_one_intervention_shared_across_planning_and_workers():
    state, calls, _ = short_mixed({"action": "supply_data", "data": DATA},
                                  missing_task="data", worker=EmptyFirst())
    assert len(calls) == 1 and state["result"].outcome == "partial_answer"


@pytest.mark.parametrize("key,expected", [
    ("first@higher", "BTA"), ("first@lower", "ALP"), ("first@explained", "ALP"),
    ("first@ALP", None), ("first@XYZ", None), ("first", None), ("other@lower", None),
])
def test_member_binding_is_server_verified(key, expected):
    state, _, _ = mixed("lower")
    first = ConversationTurn(
        id="first", conversation_id="session", sequence=1, started_at="now", status="completed",
        input=TurnInput(client_key="first", expected_revision=0, raw_message=AMOUNTS + WHY),
        result=state["result"],
    )
    target = {"history_turn": key, "report_fy": 2025, "fact_fy": 2025}
    scope = {"targets": [target], "amount": "that issuer"}
    out, _, stages = run("that issuer", scope, {"data": DATA}, short=True, previous=first)
    if expected:
        assert out["plan"].history_source_turn_ids == ("first",)
        assert out["plan"].report_document_ids == (expected + "-2025",)
    else:
        assert "financial_data" not in stages


def test_deadline_and_cancellation_are_not_repairable():
    from finrag.agent.policy import PolicyStop

    for opts in ({"cancelled": lambda: True}, {"budget": RunPolicy(max_nodes=1)}):
        with pytest.raises(PolicyStop):
            short_mixed(RETRY, worker=EmptyFirst(), **opts)


@pytest.mark.parametrize("operation,unit,expected", [("annual_difference", "source", 5), ("yoy", "percent", 50)])
def test_repaired_calculation_reuses_same_operand_compiler(operation, unit, expected):
    scope = {"amount": "earnings change", "targets": TARGETS[:1]}
    data = dict(DATA, operation=operation, unit=unit)
    kwargs = {"corpus": [sample("ALP", 15)], "extra_facts": (sample("ALP", 10, fact_year=2024)[1],), "short": True}
    q = "ALP FY25 earnings change"
    a, _, _ = run(q, scope, {"data": data}, **kwargs)
    b, _, _ = run(q, scope, {}, review={"action": "supply_data", "data": data}, **kwargs)
    assert a["verified_receipt"] == b["verified_receipt"]
    assert b["verified_receipt"].values[-1].value == expected


@pytest.mark.parametrize("adaptive,limit,calls", [(False, 2, 1), (True, 1, 1), (True, 2, 2)])
def test_short_live_adapter_charges_optional_review_only_when_permitted(adaptive, limit, calls):
    import json

    from finrag.agent.policy import bind_control
    from finrag.financial.short_dialogue import TurnProposal

    doc, fact = sample("ALP", 15)
    worker = Research(None)
    replies = [
        TurnProposal(clarification=None, targets=TARGETS[:1], excluded=[], cutoff=None, save_quote=None,
                     data=dict(DATA, quote="profit"), research=None, unsupported=None).model_dump_json(),
        json.dumps({"accept": True}),
    ]
    used = []

    def generate(messages, response_format, max_tokens, purpose):
        assert response_format["json_schema"]["strict"]
        used.append(purpose)
        return {"answer": replies.pop(0), "finish_reason": "stop"}

    worker.model = SimpleNamespace(generate_structured=generate)
    worker.store = SimpleNamespace(catalog=lambda: Catalog([doc]))
    executor = FinancialTurnExecutor(worker, supervised=True, short_policy="bounded" if adaptive else "single")
    executor.read = lambda *_: [fact]
    turn = ConversationTurn(
        id="open", sequence=1, conversation_id="local", started_at="now",
        input=TurnInput(client_key="start", expected_revision=0, raw_message="ALP FY25 earnings"))
    session = Conversation(id="local", owner_id="owner", created_at="now", default_as_of=DAY)
    prepared = prepare_research_turn(session, turn, [])
    trace, control = Trace(turn.id, {}), RunControl("trial", RunPolicy(max_model_calls=limit))
    with bind_control(control):
        result = executor(prepared, turn, trace, control)
    assert used == ["supervisor_planning", "supervisor_gap_review"][:calls]
    assert control.model_calls == calls and control.provider_calls == 0
    assert result.outcome == ("answered" if calls == 2 else "invalid_result")


@pytest.mark.parametrize("foreign,superseded", [(False, False), (True, False), (False, True)])
def test_third_turn_can_bind_the_original_group_without_reading_another_session(foreign, superseded):
    from finrag.financial.short_dialogue import recent_context

    state, _, _ = mixed()
    history = []
    for seq in [1, 2]:
        history.append(ConversationTurn(
            id=f"old{seq}", sequence=seq, conversation_id="foreign" if seq == 1 and foreign else "session",
            started_at="now", status="completed", result=state["result"],
            input=TurnInput(client_key=f"prev{seq}", expected_revision=seq-1, raw_message=AMOUNTS + WHY,
                            interaction="topic_switch" if superseded and seq == 2 else "message")))
    turn = ConversationTurn(
        id="new", conversation_id="session", sequence=3, started_at="now",
        input=TurnInput(client_key="third", expected_revision=2, raw_message="Compare the original pair"))
    session = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=DAY)
    work = Work(FinancialTurnExecutor(Research(None), supervised=True), prepare_research_turn(session, turn, history),
                turn, Trace(turn.id, {}), RunControl("trial", RunPolicy(), provider_calls_enabled=False),
                Catalog([sample("ALP", 6)[0], sample("BTA", 11)[0]]))
    visible = [x.turn_id for x in recent_context(work).recent_users if x.verified_filings]
    assert ("old1" in visible) == (not foreign and not superseded)
    assert "old2" in visible


@pytest.mark.parametrize("issue", ["valid", "missing", "wrong_hash", "foreign", "cutoff"])
def test_research_only_citation_can_identify_a_filing_without_guessing_a_metric(issue):
    from finrag.financial.short_dialogue import recent_context

    doc, _ = sample("ALP", 1)
    cite = {"document_id": doc.id, "document_hash": "f" * 64 if issue == "wrong_hash" else doc.sha256,
            "publication_id": "p", "chunk_id": "c", "spans": [{"block_id": "b", "start": 0, "end": 4}]}
    result = TurnResult(
        route="retrieve_full", outcome="answered", answer="Growth [E1]", report_document_ids=[doc.id],
        disclosure_as_of=DAY, presentation=None if issue == "missing" else {
            "as_of": DAY if issue != "cutoff" else date(2026, 2, 28),
            "statements": ["Growth [E1]"], "citations": {"E1": cite}},
    )
    old = ConversationTurn(
        id="prior", sequence=1, conversation_id="other" if issue == "foreign" else "session",
        started_at="now", status="completed", result=result,
        input=TurnInput(client_key="first", expected_revision=0, raw_message="ALP drivers"))
    turn = ConversationTurn(
        id="now", sequence=2, conversation_id="session", started_at="now",
        input=TurnInput(client_key="second", expected_revision=1, raw_message="same filing"))
    session = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=DAY)
    ctx = recent_context(SimpleNamespace(prepared=prepare_research_turn(session, turn, [old]), turn=turn,
                                         catalog=Catalog([doc])))
    assert [f for u in ctx.recent_users for f in u.verified_filings] == ([("ALP", 2025)] if issue == "valid" else [])
    assert ctx.latest_focus is None


@pytest.mark.parametrize("issue", ["valid", "wrong_hash", "removed", "wrong_issuer", "late"])
def test_verified_request_pins_are_private_and_rechecked_by_worker(issue):
    from finrag.agent.planner import PlanRejected, Request

    doc, _ = sample("ALP", 1)
    req = Request(question="same issuer", as_of=date(2025, 1, 1) if issue == "late" else DAY)
    req = req.within_documents([doc.id]).with_verified_history([(doc.id, doc.sha256)])
    if issue == "removed":
        req = req.within_documents(["different"])
    if issue == "wrong_hash":
        doc = doc.model_copy(update={"sha256": "c" * 64})
    company = SimpleNamespace(ticker="BTA" if issue == "wrong_issuer" else "ALP", report_years=[2025])
    plan = SimpleNamespace(companies=[company], as_of=DAY)
    assert not Request.model_validate(req.model_dump()).history_provenance(Catalog([doc]), plan)
    if issue == "valid":
        assert req.history_provenance(Catalog([doc]), plan) == "ALP"
    else:
        with pytest.raises(PlanRejected, match="unverified_history_pin"):
            req.history_provenance(Catalog([doc]), plan)


@pytest.mark.parametrize("msg,ref,valid", [
    ("Use FY25 annual report for earnings", "prior@issuer", True),
    ("FY25 earnings", "prior@issuer", False),
    ("Use FY25 annual report for earnings", "prior", False),
    ("Use FY25 annual report for earnings", "other@issuer", False),
    ("Use FY24 annual report for earnings", "prior@issuer", False),
    ("Use BTA FY25 annual report for earnings", "prior@issuer", False),
])
def test_edition_change_requires_explicit_filing_and_verified_issuer(msg, ref, valid):
    corpus = [sample("ALP", 10, 2024, 2024), sample("ALP", 20), sample("BTA", 30)]
    q = "ALP FY24 earnings"
    state, _, _ = run(q, {"amount": q, "targets": [dict(TARGETS[0], fact_fy=2024, report_fy=2024)]},
                      {"data": DATA}, corpus=corpus)
    old = ConversationTurn(id="prior", conversation_id="session", sequence=1, started_at="now",
                           status="completed", result=state["result"],
                           input=TurnInput(client_key="first", expected_revision=0, raw_message=q))
    scope = {"targets": [{"history_turn": ref, "fact_fy": 2025, "report_fy": 2025}], "amount": "earnings"}
    result, _, _ = run(msg, scope, {"data": DATA}, short=True, previous=old, corpus=corpus)
    assert ("verified_receipt" in result) == valid
    if valid:
        assert result["plan"].report_document_ids == ("ALP-2025",)


@pytest.mark.parametrize("choice,ok", [("earnings", True), ("fake", False), (None, False)])
def test_relink_only_a_single_grounded_quote(choice, ok):
    scope = {"amount": "net profit", "targets": TARGETS[:1]}
    patch = {"action": "restore_quote", "binding": choice} if choice else {"action": "stop"}
    result, _, stages = run("ALP FY25 earnings", scope, {"data": DATA}, short=True, review=patch)
    assert ("verified_receipt" in result) == ok
    assert "supervisor_review" in stages


@pytest.mark.parametrize("query,ok", [("FY24 vs FY23 hiring", True), ("hiring", False)])
def test_disclosure_period_must_survive_query(query, ok):
    q = "ALP FY25 annual report. Compare FY24 and FY23 hiring."
    scope = {"targets": TARGETS[:1], "explanation": "Compare FY24 and FY23 hiring."}
    out, calls, _ = run(q, scope, {"research": dict(RESEARCH, subject="independent", query=query)}, short=True)
    assert bool(calls) == ok
    if not ok:
        assert out["result"].error_code == "explicit_year_lost"


@pytest.mark.parametrize("change", ["none", "plan", "hash", "request", "config", "documents"])
def test_handoff_is_bound_to_inputs_and_document_snapshot(change):
    from finrag.agent.planner import PlanRejected, Request
    from finrag.financial.staged import Disclosure, Understanding, research_plan, resolve_scope

    doc, _ = sample("ALP", 10)
    catalog, config = Catalog([doc]), PipelineConfig()
    req = Request(question="ALP FY25 hiring", as_of=DAY)
    ctx = SimpleNamespace(cutoff_locked=False, recent_users=[], archived_user=None,
                          required_history_turn_id=None, history_ticker=None)
    scope = resolve_scope(Understanding(targets=TARGETS[:1], explanation="hiring"), req, ctx, catalog)
    plan = research_plan(scope, Disclosure(query="hiring", subject="independent"), req, catalog, config)
    req = req.within_documents([doc.id]).with_checked_plan(catalog, plan, config)
    assert not Request.model_validate(req.model_dump()).check_handoff(catalog, plan, config)
    if change == "plan":
        plan.tasks[0].dense_queries = ["other"]
    if change == "hash":
        catalog = Catalog([doc.model_copy(update={"sha256": "b"*64})])
    if change == "request":
        req = req.model_copy(update={"question": "other"})
    if change == "config":
        config = config.model_copy(update={"max_tasks": config.max_tasks + 1})
    if change == "documents":
        req = req.within_documents(["other"])
    if change == "none":
        assert req.check_handoff(catalog, plan, config)
    else:
        with pytest.raises(PlanRejected):
            req.check_handoff(catalog, plan, config)


@pytest.mark.parametrize("mention,reply,ok,called", [
    ("ALP", "source", True, True),
    ("ALP", "source@issuer", False, True),
    ("ALP", "another", False, True),
    ("BTA", "source", False, False),
    ("unknown", "source", False, False),
])
def test_optional_relink_cannot_change_the_model_issuer_or_choose_another_turn(mention, reply, ok, called):
    q = "ALP FY25 earnings"
    result, _, _ = run(q, {"targets": TARGETS[:1], "amount": "earnings"}, {"data": DATA})
    old = ConversationTurn(id="source", conversation_id="session", sequence=1, started_at="now",
                           status="completed", result=result["result"],
                           input=TurnInput(client_key="first", expected_revision=0, raw_message=q))
    scope = {"amount": "earnings", "targets": [dict(TARGETS[0], mention=mention)]}
    out, _, stages = run("Same earnings please", scope, {"data": DATA}, short=True, previous=old,
                         review={"action": "link_history", "binding": reply})
    assert ("supervisor_review" in stages) == called
    assert ("verified_receipt" in out) == ok
    if ok:
        assert out["plan"].history_source_turn_ids == ("source",)


def test_repair_cannot_expand_scope_or_retry_again_on_an_empty_disclosure():
    q = "ALP FY25 hiring"
    scope = {"targets": TARGETS[:1], "explanation": "recruitment"}
    research = {"research": dict(RESEARCH, subject="independent")}
    _, requests, stages = run(q, scope, research, short=True, worker=EmptyFirst(),
                              review={"action": "restore_quote", "binding": "hiring"})
    assert stages["supervisor_review"]["action"] == "restore_quote"
    assert len(requests) == 1
    bad, requests, _ = run(q, scope, research, short=True, review={
        "action": "restore_quote", "binding": "hiring", "data": DATA,
    })
    assert not requests and bad["result"].error_code == "ungrounded_requirement"


def test_model_source_options_omit_unverified_turn_and_keep_its_question():
    import json

    from finrag.agent.conversation_planning import ConversationPlanningContext
    from finrag.agent.planner import PlanRejected, Request
    from finrag.financial.planning import messages, request_proposal, response_format
    from finrag.financial.short_dialogue import conversation_messages, expand_references
    from finrag.financial.staged import Understanding

    ctx = ConversationPlanningContext(recent_users=[
        PriorUserTurn(turn_id="source-from-server", question="ORB earnings", verified_filings=[("ORB", 2022)]),
        PriorUserTurn(turn_id="unverified", question="suggested another company"),
    ])
    req = Request(question="same document", as_of=DAY)
    payload, refs = conversation_messages(messages("combined", req, ctx, strict=True), ctx)
    assert refs == {"h1": "source-from-server", "h1@issuer": "source-from-server@issuer"}
    assert json.loads(payload[-1]["content"])["history"][-1] == {"question": "suggested another company"}
    assert not any(r.turn_id in payload[-1]["content"] for r in ctx.recent_users)

    def check(messages, wire, max_tokens):
        field = wire["json_schema"]["schema"]["$defs"]["Subject"]["properties"]["history_turn"]
        assert field["anyOf"] == [{"type": "string", "enum": sorted(refs)}, {"type": "null"}]
        return {"finish_reason": "stop", "answer": "{}"}

    request_proposal(SimpleNamespace(generate_structured=check), payload, references=refs)
    assert "enum" not in response_format("combined")["json_schema"]["schema"]["$defs"]["Subject"][
        "properties"]["history_turn"]["anyOf"][0]
    for key in ["h1", "h2", "h1@higher", "source-from-server", "unverified"]:
        scope = Understanding(targets=[{"history_turn": key, "report_fy": 2022, "fact_fy": 2022}])
        if key == "h1":
            assert expand_references(scope, refs).targets[0].history_turn == "source-from-server"
        else:
            with pytest.raises(PlanRejected, match="unresolved_history"):
                expand_references(scope, refs)


@pytest.mark.parametrize("explained", ["ORB", None])
def test_only_verified_group_roles_are_visible_to_planner(explained):
    from finrag.agent.conversation_planning import ConversationPlanningContext, PeerReference
    from finrag.agent.planner import Request
    from finrag.financial.planning import messages
    from finrag.financial.short_dialogue import conversation_messages

    ctx = ConversationPlanningContext(recent_users=[
        PriorUserTurn(turn_id="prior", question="Compare", verified_filings=[("ORB", 2021), ("PINE", 2021)],
                      verified_order=PeerReference(metric="revenue", higher=("PINE", 2021), lower=("ORB", 2021),
                                                   explained_issuer=explained)),
    ])
    payload = messages("combined", Request(question="that one", as_of=DAY), ctx, strict=True)
    _, refs = conversation_messages(payload, ctx)
    assert set(refs) == {"h1@ORB", "h1@PINE", "h1@higher", "h1@lower"} | (
        {"h1@explained"} if explained else set())
    assert "h1" not in refs


@pytest.mark.parametrize("metric", ["net_income", "net_margin"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("direction", ["higher", "lower"])
@pytest.mark.parametrize("mode", ["valid", "tie", "missing", "wrong_period"])
def test_compare_periods_in_a_single_filing(metric, reverse, direction, mode):
    class ExplainYear(Research):
        def __call__(self, prepared, turn, trace, control):
            chosen = prepared.plan.temporal_scope.analysis_period
            assert chosen == f"FY{expected}"
            assert prepared.plan.companies[0].report_years == [2025]
            assert prepared.request._source_documents == {"ALP-2025"}
            result = super().__call__(prepared, turn, trace, control)
            year = 2022 if mode == "wrong_period" else expected
            text = f"FY{year} 的变化源于业务扩张[E1]。"
            trace.data["generation"]["structured_answer"]["sections"][0]["answer"] = text
            return result.model_copy(update={"answer": text})

    worker = ExplainYear(None)
    # Income rose while margin fell. Ranking raw numerators would pick the wrong period.
    expected = 2025 if (direction == "higher") == (metric == "net_income") else 2024
    q = f"ALP FY25 vs FY24 earnings. Explain the {direction} year."
    targets = [TARGETS[0], dict(TARGETS[0], fact_fy=2024)]
    scope = {"targets": list(reversed(targets)) if reverse else targets, "amount": "FY25 vs FY24 earnings",
             "explanation": f"Explain the {direction} year."}
    tasks = {"research": dict(RESEARCH, subject=direction),
             "data": dict(DATA, metric=metric, unit="source" if metric == "net_income" else "percent")}
    amounts = [(2025, 20, 100), (2024, 10, 50 if mode == "tie" else 25)]
    if mode == "tie" and metric == "net_income":
        amounts[1] = (2024, 20, 25)
    facts = [sample("ALP", v, fact_year=y, metric=m)[1] for y, income, revenue in amounts
             for m, v in [("net_income", income), ("revenue", revenue)] if mode != "missing" or y == 2025]
    state, calls, stages = run(q, scope, tasks, short=True, worker=worker,
                               corpus=[(sample("ALP", 1)[0], facts[0])], extra_facts=tuple(facts[1:]))
    assert state["schedule"] == "serial"
    assert not state["result"].peer_order
    if mode == "valid":
        assert state["result"].outcome == "answered", state["result"]
        assert stages["verify_selection"]["accepted"]
        assert stages["financial_review_data"]["handoff"]["selected_fact_fy"] == expected
    else:
        assert state["result"].outcome != "answered"
        assert "业务扩张" not in state["result"].answer
        assert bool(calls) == (mode == "wrong_period")


@pytest.mark.parametrize("action", ["link_history", "restore_quote"])
@pytest.mark.parametrize("accepted", [True, False])
def test_binding_confirmation_cannot_rewrite_the_supplied_source(action, accepted):
    import json

    from finrag.financial.short_dialogue import review_model

    question = "In that report, what drove the change?"
    candidate = question if action == "restore_quote" else "server-internal-id@issuer"

    def generate(messages, response_format, max_tokens, purpose):
        assert set(response_format["json_schema"]["schema"]["properties"]) == {"accept"}
        assert "server-internal-id" not in str(messages)
        return {"finish_reason": "stop", "answer": json.dumps({"accept": accepted})}

    work = SimpleNamespace(control=RunControl("trial", RunPolicy()), trace=Trace("trial", {}),
                           prepared=SimpleNamespace(request=SimpleNamespace(question=question)),
                           executor=SimpleNamespace(legacy=SimpleNamespace(
                               model=SimpleNamespace(generate_structured=generate))))
    result = review_model(work, {"allowed": [action, "stop"], "candidate": candidate})
    assert result == ({"action": action, "binding": candidate} if accepted else {"action": "stop"})


@pytest.mark.parametrize("prior, selectable", [([], False), ([("ALP", 2022)], False), ([("ORB", 2022)], True)])
def test_same_report_hint_requires_agreeing_verified_history(prior, selectable):
    import json

    from finrag.agent.conversation_planning import ConversationPlanningContext
    from finrag.financial.short_dialogue import conversation_messages

    ctx = ConversationPlanningContext(recent_users=[
        PriorUserTurn(turn_id="former", question="prior", verified_filings=prior),
        PriorUserTurn(turn_id="recent", question="latest", verified_filings=[("ORB", 2022)]),
    ])
    payload, _ = conversation_messages([{"content": ""}, {"content": "{}"}], ctx)
    hint = json.loads(payload[-1]["content"]).get("same_report")
    assert hint == ({"history_turn": "h2", "ticker": "ORB", "report_fy": 2022} if selectable else None)


@pytest.mark.parametrize("issuer", ["ALP", "BTA", None])
def test_discussed_subject_is_distinct_from_a_comparison(issuer):
    import json

    from finrag.agent.conversation_planning import ConversationPlanningContext, PeerReference
    from finrag.financial.short_dialogue import conversation_messages

    order = PeerReference(metric="sales", higher=("ALP", 2020), lower=("BTA", 2020), explained_issuer=issuer)
    ctx = ConversationPlanningContext(recent_users=[
        PriorUserTurn(turn_id="prior", question="Which?", verified_order=order,
                      verified_filings=[order.higher, order.lower]),
    ])
    payload, refs = conversation_messages([{"content": ""}, {"content": "{}"}], ctx)
    data = json.loads(payload[-1]["content"])
    assert "same_report" not in data
    if issuer:
        assert data["last_subject"]["ticker"] == issuer
        assert refs[data["last_subject"]["history_turn"]] == "prior@explained"
    else:
        assert "last_subject" not in data


@pytest.mark.parametrize("numeric,disclosure", [(True, False), (False, True), (True, True)])
def test_turn_owns_each_worker_request_once(numeric, disclosure):
    from finrag.financial.planning import closed_format
    from finrag.financial.short_dialogue import TurnProposal

    proposal = TurnProposal(
        targets=TARGETS[:1], excluded=[], clarification=None, cutoff=None, save_quote=None, unsupported=None,
        data=dict(DATA, quote="earnings") if numeric else None,
        research=dict(RESEARCH, quote="why") if disclosure else None,
    )
    wire = closed_format(TurnProposal)["json_schema"]["schema"]
    assert "amount" not in wire["properties"] and "explanation" not in wire["properties"]
    assert all("quote" in wire["$defs"][name]["required"] for name in ("NumericRequest", "DisclosureRequest"))
    scope, tasks = TurnProposal.model_validate_json(proposal.model_dump_json()).compile()
    assert scope.amount == ("earnings" if numeric else None)
    assert scope.explanation == ("why" if disclosure else None)
    assert bool(tasks.data) == numeric
    assert bool(tasks.research) == disclosure
    assert "quote" not in tasks.model_dump_json()


@pytest.mark.parametrize("q,edition,allowed", [
    ("What changed?", 2021, True),
    ("What changed?", 2022, False),
    ("FY22 annual report", 2022, True),
    ("FY22 annual report", 2021, False),
    ("FY20 annual report and FY22 annual report", 2022, False),
])
def test_issuer_alias_cannot_silently_switch_a_verified_edition(q, edition, allowed):
    from finrag.agent.planner import PlanRejected
    from finrag.financial.short_dialogue import member_ref
    from finrag.financial.staged import Subject

    row = PriorUserTurn(turn_id="prev", question="prior", verified_filings=[("ZXY", 2021)])
    target = Subject(history_turn="prev@issuer", report_fy=edition, fact_fy=2020)
    if allowed:
        assert member_ref(target, [row], q, None, [target]) == ("prev", "ZXY", edition)
    else:
        with pytest.raises(PlanRejected, match="unconfirmed_new_edition"):
            member_ref(target, [row], q, None, [target])


def test_separate_trailing_references_keep_their_own_statements():
    from finrag.financial.explanation import explanation_sentences

    def clauses(text):
        return list(explanation_sentences(text, inline_suffix=True))

    assert clauses("甲。[E1] 乙。[E2]") == ["甲[E1]。", "乙[E2]。"]
    assert clauses("甲。 乙[E2]。") == ["甲。", "乙[E2]。"]
    assert clauses("甲。\n[E1] 乙。[E2]")[0] == "甲。"
    assert clauses("甲。[E1] 乙。")[0] == "甲。"


@pytest.mark.parametrize("subject,has_data,compiled,allowed", [
    ("all", False, "independent", True), ("all", True, "all", True),
    ("higher", False, "higher", False), ("lower", False, "lower", False),
])
def test_dependency_requires_an_upstream_task(subject, has_data, compiled, allowed):
    from finrag.financial.short_dialogue import TurnProposal

    proposal = TurnProposal(
        targets=TARGETS[:1], excluded=[], clarification=None, cutoff=None, save_quote=None, unsupported=None,
        data=dict(DATA, quote="earnings") if has_data else None,
        research=dict(RESEARCH, subject=subject, quote="hiring"),
    )
    scope, tasks = proposal.compile()
    assert tasks.research.subject == compiled and proposal.research.subject == subject
    _, calls, _ = run("ALP FY25 earnings and hiring", scope.model_dump(), tasks.model_dump(), short=True)
    assert bool(calls) == allowed


@pytest.mark.parametrize("kind", ["basis", "group"])
@pytest.mark.parametrize("issue", ["valid", "foreign", "cutoff", "hash", "id", "missing", "duplicate", "switch"])
def test_expired_receipts_expose_only_proven_origins(kind, issue):
    import json
    from dataclasses import replace

    from finrag.agent.state import SavedComparison
    from finrag.financial.planning import messages
    from finrag.financial.short_dialogue import conversation_messages, recent_context
    from finrag.serving.conversations import apply_terminal_state

    docs = [sample("ALP", 15)[0], sample("BTA", 11)[0]]
    q = "ALP FY25 report. Save FY24 earnings as baseline."
    if kind == "basis":
        scope = {"amount": q, "targets": [dict(TARGETS[0], fact_fy=2024)], "save_quote": "Save FY24 earnings"}
        state, _, _ = run(q, scope, {"data": DATA}, corpus=[sample("ALP", 15, 2025, 2024)], short=True)
    else:
        state, _, _ = mixed(short=True)
    result = state["result"]
    c = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=DAY)
    old = ConversationTurn(
        id="origin", conversation_id="session", sequence=1, started_at="now", status="completed", result=result,
        input=TurnInput(client_key="old", expected_revision=0, raw_message="private earlier wording"),
    )
    apply_terminal_state(c, old)
    if kind == "basis":
        c.comparison_baseline = SavedComparison(basis=result.comparison_definition, confirmed_in_turn_id=old.id)
    else:
        assert c.peer_turn_id == old.id
    c = Conversation.model_validate_json(c.model_dump_json())
    if issue == "hash":
        docs[0] = docs[0].model_copy(update={"sha256": "f"*64})
    elif issue == "cutoff":
        c.default_as_of = date(2026, 2, 28)
    elif issue == "id":
        old.id = "wrong"
    elif issue == "foreign":
        old.conversation_id = "other"
    current = ConversationTurn(
        id="now", sequence=4, conversation_id=c.id, started_at="now",
        input=TurnInput(client_key="new", expected_revision=3, raw_message="back to the start",
                        interaction="topic_switch" if issue == "switch" else "message"),
    )
    refs = {"duplicate": (old, old), "missing": ()}.get(issue, (old,))
    p = replace(prepare_research_turn(c, current, []), archived_refs=refs)
    ctx = recent_context(SimpleNamespace(turn=current, prepared=p, catalog=Catalog(docs)))
    payload, aliases = conversation_messages(messages("combined", p.request, ctx), ctx)
    exposed = json.loads(payload[-1]["content"])
    assert "history" not in exposed and "private earlier wording" not in str(payload) and result.answer not in str(payload)
    if issue != "valid":
        assert not aliases
    elif kind == "basis":
        assert aliases == {"basis": "origin"}
        assert exposed["saved_baseline"]["fact_fy"] == 2024 and exposed["saved_baseline"]["report_fy"] == 2025
    else:
        assert aliases == {"group@higher": "origin@higher", "group@lower": "origin@lower"}


def test_current_edition_hint_keeps_issuer_without_inheriting_old_report():
    import json

    from finrag.agent.conversation_planning import ConversationPlanningContext
    from finrag.financial.short_dialogue import conversation_messages

    ctx = ConversationPlanningContext(recent_users=[
        PriorUserTurn(turn_id="old", question="Old report", verified_filings=[("ORB", 2021)])])
    msg, refs = conversation_messages([{"content": json.dumps({"question": "改看 FY23 年报"})}], ctx)
    data = json.loads(msg[-1]["content"])
    assert "same_report" not in data and data["new_report"]["report_fy"] == 2023
    assert refs[data["new_report"]["history_turn"]] == "old@issuer"


@pytest.mark.parametrize("claim,year", [(False, 2025), (True, 2028)])
def test_inference_horizon_never_becomes_a_future_fact_or_a_filing(claim, year):
    old = mixed(short=True)[0]["result"]
    prior = ConversationTurn(
        id="first", conversation_id="session", sequence=1, started_at="now", result=old, status="completed",
        input=TurnInput(client_key="one", expected_revision=0, raw_message=AMOUNTS + WHY),
    )
    q = "Can we assume this same growth in FY28?"
    scope = {"targets": [{"history_turn": "first@higher", "report_fy": 2025, "fact_fy": year}], "explanation": q}
    tasks = {"unsupported": q} if claim else {"research": dict(RESEARCH, subject="independent")}
    state, queries, _ = run(q, scope, tasks, short=True, previous=prior)
    assert not queries
    result = state["result"]
    assert result.outcome == "invalid_result"


@pytest.mark.parametrize("gap", ["future_result", "insufficient_inputs", "outside_capability"])
def test_limits_do_not_require_fake_worker_targets(gap):
    from finrag.agent.planner import PlanRejected
    from finrag.financial.short_dialogue import TurnProposal

    q = "Is that enough to know next year's loss?"
    proposal = TurnProposal(clarification=None, targets=[], excluded=[], cutoff=None, save_quote=None,
                            unsupported={"quote": q, "reason": gap}, research=None, data=None)
    result = proposal.limitation(q)
    assert result.answer and result.outcome == "insufficient_evidence"
    assert not result.report_document_ids and not result.comparison_definition
    for candidate, msg in [(proposal, "unrelated"), (proposal.model_copy(update={"save_quote": q}), q),
                           (proposal.model_copy(update={"targets": TARGETS}), q)]:
        with pytest.raises(PlanRejected):
            candidate.limitation(msg)


@pytest.mark.parametrize("confirmed", ["lookup", "difference", None])
def test_only_confirmed_side_by_side_can_recover_an_incompatible_comparison(confirmed):
    fix = {"action": "verify_lookup", "binding": confirmed} if confirmed else {"action": "stop"}
    output, queries, stages = run(
        AMOUNTS + WHY, {"targets": TARGETS, "amount": AMOUNTS, "explanation": WHY},
        {"data": dict(DATA, operation="difference"), "research": RESEARCH}, short=True, review=fix)
    assert "supervisor_review" in stages
    if confirmed == "lookup":
        assert queries == [{"ALP-2025"}] and output["assignment"].data.metric == DATA["metric"]
        assert output["result"].outcome == "answered"
    else:
        assert not queries and output["result"].error_code == "incompatible_selection"


def test_period_projection_never_attaches_a_citation_to_another_claim():
    from finrag.financial.staged import selected_period_proof
    from finrag.financial.workflow import ResearchProof

    raw = "FY2020 improved on volume[E1]. FY2019 fell[E2]. FY2020 had other factors. Other factors[E3]."
    proof = ResearchProof({"structured_answer": {"sections": [{"answer": raw}]}}, [])
    selected, omitted = selected_period_proof(proof, 2020)
    assert omitted == 3
    assert selected.draft["structured_answer"]["sections"][0]["answer"] == "FY2020 improved on volume[E1]."
    assert proof.draft["structured_answer"]["sections"][0]["answer"] == raw
    assert selected_period_proof(proof, 2018)[0] is None


@pytest.mark.parametrize("question,visible", [("same report", False), ("as of 2024-12-30", True)])
def test_planning_wire_disallows_a_cutoff_when_not_supplied(question, visible):
    import json

    from finrag.financial.planning import request_proposal

    def check(messages, wire, max_tokens):
        schema = wire["json_schema"]["schema"]
        assert schema["$defs"]["Subject"]["properties"]["history_turn"] == {"type": "null"}
        assert ("anyOf" in schema["properties"]["cutoff"]) == visible
        return {"finish_reason": "stop", "answer": "{}"}

    request_proposal(SimpleNamespace(generate_structured=check),
                     [{"content": json.dumps({"question": question})}], references={})


@pytest.mark.parametrize("decision,expected", [
    ("stop", "invalid_result"), ("supply_data", "invalid_result"),
    ("clarify_metric", "clarification_required"), ("future_result", "insufficient_evidence"),
])
def test_terminal_review_can_never_dispatch_a_worker(decision, expected):
    question = "Would the same effects apply?"
    scope = {"targets": [dict(TARGETS[0], history_turn="missing")], "explanation": question}
    state, queries, stages = run(question, scope, {"research": dict(RESEARCH, subject="independent")},
                                 short=True, review={"decision": decision})
    assert state["result"].outcome == expected
    assert not queries and "financial_data" not in stages
    assert bool(state["result"].pending) == (expected == "clarification_required")
    assert not state["result"].report_document_ids


def test_ranked_query_projects_only_comparison_members():
    from finrag.financial.explanation import selected_query

    catalog = Catalog([sample("ALP", 15)[0], sample("BTA", 11)[0]])
    group = {"ALP", "BTA"}
    for text in ("ALP asset lifetime", "ALP BTA asset lifetime", "ALP ALP asset lifetime"):
        assert selected_query(text, "BTA", group, catalog) == "BTA asset lifetime"
    for text in ("ALPHABET asset lifetime", "BTA asset lifetime", "asset lifetime"):
        assert selected_query(text, "BTA", group, catalog) == text


def formula_request(operation="difference", metric="fcf", unit="source", *, subject="independent",
                    confirmed=False, targets=None, **kwargs):
    quote = "Give the annual measure."
    explanation = "Describe the hiring policy."
    scope = {"targets": targets or TARGETS[:1], "amount": quote, "explanation": explanation}
    task = {"data": {"operation": operation, "metric": metric, "unit": unit},
            "research": dict(RESEARCH, subject=subject)}
    review = {"action": "verify_lookup", "binding": "lookup"} if confirmed else {"action": "stop"}
    return run(f"ALP FY25. {quote} {explanation}", scope, task, short=True, review=review, **kwargs)


@pytest.mark.parametrize("metric,op,unit,inputs,expected", [
    ("net_margin", "percentage_point_change", "percent", ("net_income", "revenue"), 25),
    ("gross_margin", "percentage_point_change", "percent", ("gross_profit", "revenue"), 25),
    ("fcf", "difference", "source", ("operating_cash_flow", "cash_ppe"), -15),
])
def test_formula_needs_confirmation_and_preserves_metric(metric, op, unit, inputs, expected):
    rows = [sample("ALP", v, metric=k) for k, v in zip(inputs, [5, 20], strict=True)]
    state, calls, stages = formula_request(op, metric, unit, confirmed=True, corpus=rows[:1],
                                           extra_facts=(rows[1][1],))
    assert "supervisor_review" in stages and calls == [{"ALP-2025"}]
    assert state["assignment"].data.operation == "lookup"
    assert state["assignment"].data.metric == metric
    assert state["assignment"].data.unit == unit
    assert state["verified_receipt"].values[0].value == expected


@pytest.mark.parametrize("op,metric,unit", [
    ("difference", "fcf", "source"), ("average", "revenue", "source"),
    ("lookup", "inventory", "percent"), ("percentage_point_change", "net_margin", "percentage_points"),
])
def test_failed_arithmetic_can_only_preserve_an_independent_disclosure(op, metric, unit):
    state, calls, stages = formula_request(op, metric, unit)
    assert calls == [{"ALP-2025"}] and "financial_data" not in stages
    result = state["result"]
    assert result.outcome == "partial_answer" and "[E1]" in result.answer and "未提供计算结果" in result.answer
    assert not result.resolved_intent and not result.comparison_definition and not result.baseline_mutation
    assert stages["financial_join"]["financial_amount"] == "invalid_request"
    assert stages["assign"]["data_gap"] == state["data_gap"]


@pytest.mark.parametrize("subject", ["higher", "lower", "all"])
def test_invalid_data_never_authorizes_dependent_research(subject):
    state, calls, stages = formula_request(subject=subject)
    assert not calls and "financial_data" not in stages and state["result"].error_code


def test_partial_never_uses_unverified_filing_or_future_column():
    state, calls, _ = formula_request(evidence="BTA-2025")
    assert calls and not state["result"].answer
    state, calls, _ = formula_request(targets=[dict(TARGETS[0], fact_fy=2026)])
    assert not calls and state["result"].error_code == "future_column"


def test_actual_comparison_of_derived_results_is_not_a_lookup():
    rows = [sample(t, v, metric=k) for t, a in (("ALP", 25), ("BTA", 50))
            for k, v in (("net_income", a), ("revenue", 100))]
    state, _, stages = run(AMOUNTS, {"amount": AMOUNTS, "targets": TARGETS}, {
        "data": {"metric": "net_margin", "operation": "percentage_point_change", "unit": "percentage_points"},
    }, short=True, review={"action": "verify_lookup", "binding": "lookup"},
        corpus=rows[::2], extra_facts=tuple(row[1] for row in rows[1::2]))
    assert "supervisor_review" not in stages and state["assignment"].data.operation == "percentage_point_change"
    assert state["verified_receipt"].values[0].value == -25


@pytest.mark.parametrize("alias,ambiguous,allowed", [
    ("甲木科技", False, True), ("alpine Foundry", False, True),
    ("甲木科技", True, False), ("Alpine FoundryX", False, False), ("ALPHA", False, False),
])
def test_registered_mention_must_be_literal_and_unambiguous(alias, ambiguous, allowed):
    companies = [{"ticker": "ALP", "aliases": ["甲木科技", "Alpine Foundry"]},
                 {"ticker": "BTA", "aliases": ["甲木科技"] if ambiguous else []}]
    question = f"{alias} FY25 earnings"
    state, _, stages = run(question, {"amount": "earnings", "targets": TARGETS[:1]}, {"data": DATA},
                           short=True, companies=companies, review={"action": "stop"})
    assert ("financial_data" in stages) == allowed
    if allowed:
        assert state["bound_scope"].targets[0].company.source_mention == alias
        assert state["result"].outcome == "answered"


def test_normalized_alias_does_not_undo_exclusion():
    state, calls, stages = run("Exclude Alpine. BTA FY25 earnings",
                              {"amount": "earnings", "excluded": ["Exclude Alpine."], "targets": TARGETS[:1]},
                              {"data": DATA}, short=True, review={"action": "stop"},
                              companies=[{"ticker": "ALP", "aliases": ["Alpine"]}])
    assert not calls and "financial_data" not in stages and state["result"].error_code


@pytest.mark.parametrize("mismatch", ["altered", "cross_paragraph", "duplicate", "other_source", "partial", None])
def test_source_passage_must_be_whole_unique_and_contiguous(mismatch):
    from finrag.financial.explanation import project_source_quotes

    a, b = "Demand increased.", "Shipping costs rose."
    content = f"{a} {b}"
    actual = {"altered": content.replace("rose", "fell"), "cross_paragraph": f"{a}\n{b}",
              "duplicate": f"{content} {content}", "partial": "Retail " + content}.get(mismatch, content)
    proof = [{"citation": "E2" if mismatch == "other_source" else "E1", "text": actual}]
    result = project_source_quotes(f"An unverified aside. “{content}”[E1]。", proof)
    assert "aside[E1]" not in result and "aside.[E1]" not in result
    assert result.count("[E1]") == (0 if mismatch else 2)
    if not mismatch:
        assert f"“{a}”[E1]" in result and f"“{b}”[E1]" in result


def test_exact_source_passage_never_bypasses_selected_year():
    from finrag.financial.staged import selected_period_proof
    from finrag.financial.workflow import ResearchProof

    text = "Demand increased in FY2023. Freight fell in FY2024."
    draft = {"structured_answer": {"sections": [{"answer": f"“{text}”[E2]"}]}}
    proof = ResearchProof(draft, [{"citation": "E2", "text": text}])
    projected, dropped = selected_period_proof(proof, 2024)
    assert dropped == 1
    assert projected.draft["structured_answer"]["sections"][0]["answer"] == "“Freight fell in FY2024.”[E2]。"


def test_data_gap_keeps_writer_scoped_and_never_accepts_an_uncited_draft():
    class Uncited(Research):
        def __call__(self, prepared, turn, trace, control):
            assert prepared.explanation_only and prepared.request._checked_plan
            assert [need.id for need in prepared.plan.needs] == ["explanation"]
            result = super().__call__(prepared, turn, trace, control)
            trace.data["generation"]["structured_answer"]["sections"][0]["answer"] = "A different unsupported claim."
            return result

    state, calls, stages = formula_request(worker=Uncited(None))
    assert calls and "financial_data" not in stages
    assert state["result"].outcome == "insufficient_evidence"
    assert not state["result"].answer and not state["result"].report_document_ids


def test_incomplete_calculation_cannot_save_a_baseline():
    text = "ALP FY25. Save earnings as my base. Discuss hiring."
    scope = {"amount": "earnings", "save_quote": "Save earnings as my base.",
             "targets": TARGETS[:1], "explanation": "Discuss hiring."}
    tasks = {"data": dict(DATA, unit="percent"), "research": dict(RESEARCH, subject="independent")}
    state, calls, stages = run(text, scope, tasks, short=True, review={"action": "stop"})
    assert not calls and "financial_data" not in stages and state["result"].error_code
    assert not state["result"].comparison_definition


def test_formula_prompt_uses_the_registered_operations_without_an_alias_table():
    from finrag.financial.short_dialogue import turn_instructions
    from finrag.financial.tools import DERIVED

    instructions = turn_instructions()
    for key, definition in DERIVED.items():
        assert f"{key}={definition.formula}" in instructions


@pytest.mark.parametrize("metric,numerator", [("gross_margin", "gross_profit"), ("net_margin", "net_income")])
@pytest.mark.parametrize("reverse", [True, False])
def test_bounded_difference_of_rates_keeps_source_order(metric, numerator, reverse):
    corpus = [sample(t, n, metric=numerator) for t, n in (("ALP", 9), ("BTA", 7))]
    sales = tuple(sample(t, 40, metric="revenue")[1] for t in ("ALP", "BTA"))
    targets = TARGETS[::-1] if reverse else TARGETS
    q = f"{targets[0]['mention']} minus {targets[1]['mention']} FY25 margin in points"
    task = {"metric": metric, "operation": "difference", "unit": "percentage_points"}
    state, _, stages = run(q, {"targets": targets, "amount": q}, {"data": task}, short=True,
                           review={"action": "stop"}, corpus=corpus, extra_facts=sales)
    assert "supervisor_review" not in stages
    assert stages["understand"]["assignment"]["data"]["operation"] == "difference"
    assert state["assignment"].data.operation == state["plan"].financial.operation == "percentage_point_change"
    assert state["plan"].deliveries[0].operation == "percentage_point_change"
    row, = state["verified_receipt"].values
    assert row.value == (-5 if reverse else 5)
    assert [item.target.ticker for item in row.inputs] == [t["mention"] for t in targets]


@pytest.mark.parametrize("metric,unit", [
    ("net_margin", "percent"), ("gross_margin", "source"), ("net_income", "percentage_points"),
])
def test_no_reinterpretation_of_inconsistent_rate_units(metric, unit):
    task = {"metric": metric, "operation": "difference", "unit": unit}
    state, _, stages = run(AMOUNTS, {"targets": TARGETS, "amount": AMOUNTS}, {"data": task},
                           short=True, review={"decision": "stop"})
    assert state["result"].error_code and "financial_data" not in stages


@pytest.mark.parametrize("message,repeat", [
    ("In the FY2025 annual report, give net income again.", True),
    ("FY25 年报里，净利润呢？", True),
    ("In FY2025, give net income again.", False),
    ("In the FY2024 annual report, give net income again.", False),
    ("In the FY2025 annual report of BTA, give net income.", False),
    ("Compare the FY2025 annual report with the FY2024 annual report.", False),
])
def test_only_rebind_matching_verified_report(message, repeat):
    question = "ALP FY25 net income"
    result, _, _ = run(question, {"targets": TARGETS[:1], "amount": question}, {"data": DATA})
    old = ConversationTurn(id="source", conversation_id="session", sequence=1, started_at="now",
                           status="completed", result=result["result"],
                           input=TurnInput(client_key="first", expected_revision=0, raw_message=question))
    state, _, stages = run(message, {"targets": TARGETS[:1], "amount": message}, {"data": DATA},
                           short=True, previous=old, review={"action": "stop"})
    assert ("repeat_filing" in stages) == repeat
    assert ("verified_receipt" in state) == repeat
    if repeat:
        assert state["plan"].history_source_turn_ids == ("source",)
        assert "supervisor_review" not in stages


def test_annual_basis_clarification_does_not_repeat_a_guessed_measure():
    q = "ALP and BTA FY25 year-over-year growth?"
    state, _, stages = run(q, {"targets": TARGETS, "amount": q},
                           {"data": dict(DATA, operation="yoy", unit="percent")},
                           short=True, review={"decision": "clarify_basis"})
    result = state["result"]
    assert result.pending.question == result.answer
    assert "指标" in result.answer and "净利润" not in result.answer and "financial_data" not in stages


@pytest.mark.parametrize("source,accepted", [
    ("FY25 10-K/A", False), ("FY25 10–K/A", False), ("FY25 10-K", True),
    ("FY25 annual report, excluding 10-K/A", True), ("FY25 annual report, excluding 10-K", False),
])
def test_original_filing_cannot_substitute_for_an_explicit_amendment(source, accepted):
    q = "ALP net income from " + source
    state, _, stages = run(q, {"targets": TARGETS[:1], "amount": q}, {"data": DATA},
                           short=True, review={"action": "stop"})
    assert ("verified_receipt" in state) == accepted
    if not accepted:
        assert "financial_data" not in stages and state["result"].error_code == "unsupported_filing_version"


@pytest.mark.parametrize("kind", ["research", "mixed", "selected"])
def test_checked_disclosure_binds_each_claim_in_the_actual_answer_node(kind):
    import json

    from finrag.agent import nodes
    from finrag.serving.config import ServingConfig

    class Writer(Research):
        config = ServingConfig(claim_delivery=True)

        def generate(self, messages, **_):
            assert '"claims"' in messages[0]["content"]
            assert "missing_evidence" in messages[0]["content"]
            return {"finish_reason": "stop", "answer": json.dumps({"claims": [
                {"text": "招聘增加源于第二处仓库开业", "sources": [{"id": "E1", "quote": "another warehouse opened"}]},
                {"text": "培训延迟限制了入职人数", "sources": [{"id": "E2", "quote": "Training delays limited starts"}]},
            ], "missing_evidence": []})}

        def __call__(self, prepared, turn, trace, control):
            plan, req = prepared.plan, prepared.request
            doc, = req._source_documents
            self.queries.append(doc)
            ev = [{"citation": "E" + str(i), "document_id": doc, "fiscal_year": 2025,
                   "ticker": doc.split("-")[0], "text": text, "filed_at": "2026-02-01",
                   "source_url": "https://example.org/" + doc.split("-")[0]} for i, text in enumerate(
                ["Hiring increased as another warehouse opened.", "Training delays limited starts."], 1)]
            trace.data.update(plan=plan.model_dump(mode="json"), runtime_evidence=ev,
                              inputs={"original_question": req.question, "as_of": str(req.as_of),
                                      "confirmed_context": {}, "reading_context": ""})
            ctx = SimpleNamespace(trace=trace, data=trace.data, supervisor_resolution=None,
                                  catalog=Catalog([sample(doc.split("-")[0], 1)[0]]),
                                  config=self.config, explanation_only=prepared.explanation_only,
                                  conversation_planning=None, model=self)
            generated = nodes.answer({"request": req, "plan": plan, "evidence": ev}, SimpleNamespace(context=ctx))
            assert len(generated["generation"]["claim_bindings"]) == 2
            return TurnResult(outcome="answered", answer=generated["generation"]["answer"], report_document_ids=[doc])

    worker = Writer(None)
    if kind == "selected":
        out, docs, _ = mixed(subject="higher", short=True, review={"action": "stop"}, worker=worker)
    else:
        detail = "Explain hiring."
        scope = {"targets": TARGETS[:1], "explanation": detail}
        assignment = {"research": dict(RESEARCH, subject="independent")}
        if kind == "mixed":
            scope["amount"] = "net income"
            assignment["data"] = DATA
        q = "ALP FY25 " + ("net income. " if kind == "mixed" else "") + detail
        out, docs, _ = run(q, scope, assignment, worker=worker, short=True, review={"action": "stop"})
    assert docs == ["BTA-2025" if kind == "selected" else "ALP-2025"]
    assert out["result"].outcome == "answered"
    assert "仓库开业[E1]" in out["result"].answer and "入职人数[E2]" in out["result"].answer


@pytest.mark.parametrize("data_gap", [False, True])
@pytest.mark.parametrize("removed", [False, True])
def test_explanation_gap_keeps_its_reason_through_final_join(data_gap, removed):
    class PartialDisclosure(Research):
        def __call__(self, prepared, turn, trace, control):
            result = super().__call__(prepared, turn, trace, control)
            draft = trace.data["generation"]
            section, = draft["structured_answer"]["sections"]
            draft["claim_bindings"] = [
                {"need_id": "explanation", "text": section["answer"].split("[")[0], "sources": {"E1": ["expansion"]}},
            ]
            trace.data["runtime_evidence"][0]["text"] = "Costs rose with team expansion."
            if removed:
                draft["claim_bindings"].append(
                    {"need_id": "explanation", "text": "未交付的说明", "sources": {"E1": ["Costs"]}},
                )
            else:
                section.update(status="partial", missing_evidence=["未经校验的缺项文本"])
                result = result.model_copy(update={"outcome": "partial_answer"})
            return result

    worker = PartialDisclosure(None)
    if data_gap:
        state, _, stages = formula_request(worker=worker)
        audit = stages["financial_join"]["explanation_audit"]
    else:
        state, _, stages = mixed(short=True, review={"action": "stop"}, worker=worker)
        audit = stages["financial_join"]["explanation_validation"]
        assert stages["financial_join"]["financial_amount"] == "complete"
    answer = state["result"].answer
    assert state["result"].outcome == "partial_answer" and "团队扩张[E1]" in answer
    assert ("未提供计算结果" in answer) == data_gap
    assert "量化归因" not in answer and "未经校验的缺项文本" not in answer and "未交付的说明" not in answer
    assert ("部分解释未通过核验" if removed else "现有证据只能支持部分解释") in answer
    reason = "claim_not_delivered" if removed else "claim_evidence_missing"
    assert audit["required_explanation_gaps"] == {"explanation": reason}


class WritingResearch(Research):
    def __init__(self, *, review=None, quote="increased staffing", override=None):
        super().__init__(override)
        self.model = self
        self.calls = []
        self.review = review
        self.quote = quote

    def __call__(self, prepared, turn, trace, control):
        result = super().__call__(prepared, turn, trace, control)
        trace.data["runtime_evidence"][0]["text"] = "Costs rose due to increased staffing."
        return result

    def generate(self, messages, *, purpose, **_):
        self.calls.append((purpose, json.loads(messages[-1]["content"])))
        if purpose == "supervisor_critic":
            if isinstance(self.review, Exception):
                raise self.review
            payload = self.review or {"decision": "keep", "issues": []}
        else:
            payload = {"claims": [{"text": "员工增加推高了成本", "sources": [{"id": "E1", "quote": self.quote}]}],
                       "missing_evidence": []}
        return {"answer": json.dumps(payload), "finish_reason": "stop"}


@pytest.mark.parametrize("strategy,limit,expected", [
    ("legacy", 2, []), ("critic", 0, []), ("critic", 1, ["supervisor_synthesis"]),
    ("direct", 2, ["supervisor_synthesis"]), ("critic", 2, ["supervisor_critic", "supervisor_synthesis"]),
])
def test_supervisor_only_commits_once(strategy, limit, expected):
    worker = WritingResearch()
    state, queries, stages = mixed(worker=worker, synthesis=strategy, budget=RunPolicy(max_model_calls=limit))
    assert len(queries) == 1 and state["result"].outcome == "answered"
    assert [name for name, _ in worker.calls] == expected
    if expected:
        assert "员工增加推高了成本[E1]" in state["result"].answer
        assert len(worker.calls[-1][1]["data"]) == 2
    if len(expected) == 2:
        first, last = (req.copy() for _, req in worker.calls)
        assert first.pop("feedback") is None and last.pop("feedback")["decision"] == "keep"
        assert first == last
    assert stages["financial_join"]["financial_amount"] == "complete"


@pytest.mark.parametrize("invalid", ["critic", "writer", "timeout", "filing"])
def test_bad_advice_cannot_change_numbers_or_bypass_evidence(invalid):
    from finrag.providers.llm import ProviderFailure

    bad = {"decision": "repair", "issues": [{"requirement": "profit", "reason": "invented",
                                             "sources": ["E99"], "values": ["V99"]}]}
    worker = WritingResearch(review=ProviderFailure("timeout") if invalid == "timeout" else bad,
                             quote="never disclosed" if invalid == "writer" else "increased staffing",
                             override="BTA-2025" if invalid == "filing" else None)
    state, _, stages = mixed(worker=worker, synthesis="critic", budget=RunPolicy(max_model_calls=2))
    assert stages["financial_join"]["financial_amount"] == "complete"
    if invalid == "filing":
        assert not worker.calls and state["result"].outcome == "partial_answer"
    else:
        assert worker.calls[-1][1]["feedback"] is None and "fallback" in stages["supervisor_critic"]
        assert ("员工增加推高了成本" in state["result"].answer) == (invalid != "writer")
        assert "invented" not in state["result"].answer


def test_reviewer_only_returns_advice_and_writer_must_still_prove_it():
    advice = {"decision": "repair", "issues": [{"requirement": "Explain hiring",
              "reason": "Compare the disclosure", "sources": ["E1"], "values": ["V1"]}]}
    worker = WritingResearch(review=advice, quote="unsupported correction")
    state, _, stages = mixed(worker=worker, synthesis="critic", budget=RunPolicy(max_model_calls=2))
    assert len(worker.calls) == 2 and worker.calls[-1][1]["feedback"] == advice
    assert "fallback" in stages["supervisor_synthesis"]
    assert "团队扩张" in state["result"].answer
    assert "Compare the disclosure" not in state["result"].answer
    assert state["research_proof"].draft["structured_answer"]["sections"][0]["status"] == "supported"


class RetrievalOnly(WritingResearch):
    def __call__(self, *args, **kwargs):
        raise AssertionError("no draft or legacy Research fallback allowed")

    def collect_evidence(self, prepared, turn, trace, control):
        self.queries.append(prepared.request._source_documents)
        doc = self.override or min(self.queries[-1])
        ticker = doc.split("-")[0]
        source = {"citation": "E1", "document_id": doc, "ticker": ticker,
                  "fiscal_year": 2025, "filed_at": "2026-02-01",
                  "source_url": f"https://example.org/{ticker}", "text": "Costs rose due to increased staffing."}
        return EvidenceReceipt(prepared, prepared.plan, (source,),
                               TurnResult(outcome="retrieved", report_document_ids=[doc]))


@pytest.mark.parametrize("mode,attempts", [
    ("ok", 1), ("wrong_source", 0), ("invalid_quote", 2), ("empty", 0),
    ("repair", 2), ("no_budget", 0), ("provider_failure", 1), ("one_call", 1),
])
def test_evidence_only_worker_and_safe_delivery(mode, attempts):
    from finrag.providers.llm import ProviderFailure

    class Worker(RetrievalOnly):
        def collect_evidence(self, *args):
            if mode == "empty":
                return TurnResult(outcome="insufficient_evidence")
            return super().collect_evidence(*args)

        def generate(self, messages, **kwargs):
            self.quote = ("invented" if mode in {"invalid_quote", "one_call"} or
                          (mode == "repair" and not self.calls) else "increased staffing")
            response = super().generate(messages, **kwargs)
            if mode == "provider_failure":
                raise ProviderFailure("unavailable")
            return response

    worker = Worker(override="BTA-2025" if mode == "wrong_source" else None)
    limit = {"no_budget": 0, "one_call": 1}.get(mode, 2)
    state, _, stages = mixed(worker=worker, synthesis="evidence", short=True, budget=RunPolicy(max_model_calls=limit))
    assert [name for name, _ in worker.calls] == ["supervisor_evidence_write", "supervisor_evidence_repair"][:attempts]
    for _, payload in worker.calls:
        assert "research" not in payload and "feedback" not in payload
        assert len(payload["data"]) == 2
        assert [e["document_id"] for e in payload["evidence"]] == ["ALP-2025"]
    assert stages["financial_join"]["financial_amount"] == "complete"
    if mode in {"ok", "repair"}:
        assert state["result"].outcome == "answered"
        assert "员工增加推高了成本[E1]" in state["result"].answer
        assert stages["supervisor_evidence_write"]["repaired"] == (mode == "repair")
    else:
        assert state["result"].outcome == "partial_answer"
        assert "[E1]" not in state["result"].answer and "invented" not in state["result"].answer
        if mode not in {"empty", "wrong_source"}:
            assert "未能提供通过核验的财报解释" in state["result"].answer
