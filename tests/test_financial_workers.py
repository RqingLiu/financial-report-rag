import json
import os
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg import sql

from finrag.agent.conversation import prepare_research_turn
from finrag.agent.planner import Catalog, Need, PipelineConfig
from finrag.agent.policy import PolicyStop, RunControl, RunPolicy, current_control
from finrag.agent.state import (
    Conversation,
    ConversationTurn,
    PendingClarification,
    TurnInput,
    TurnResult,
)
from finrag.core.config import ROOT, settings
from finrag.core.files import read_jsonl
from finrag.core.models import Filing
from finrag.core.tracing import Trace
from finrag.financial.data_agent import select_tool
from finrag.financial.explanation import repeats_amount
from finrag.financial.facts import extract_facts
from finrag.financial.supervisor_skill import review_coverage
from finrag.financial.tools import Target, ToolCall, execute_tool, valid_receipt
from finrag.financial.workflow import FinancialTurnExecutor, choose_dispatch, compile_supervisor
from finrag.serving.api import create_app
from finrag.serving.conversation_api import live_factory
from finrag.serving.conversations import ConversationRepository
from finrag.serving.resources import load_config, resources

CUTOFF = date(2026, 3, 1)


@pytest.fixture(scope="module")
def filings():
    return [Filing.model_validate(row) for path in (
        "data/sources.jsonl", "data/generalization/sources.jsonl",
    ) for row in read_jsonl(ROOT / path)]


@pytest.fixture(scope="module")
def facts(filings):
    files = {f.id: ROOT / "data/raw" / f"{f.id}.html" for f in filings}
    if not all(p.is_file() for p in files.values()):
        pytest.skip("published SEC originals required")
    return [row for f in filings for row in extract_facts(files[f.id].read_bytes(), f, filings)]


def tool(operation, metric, *targets):
    return ToolCall(operation=operation, metric=metric,
                    targets=[Target(ticker=t, year=y) for t, y in targets])


def test_supervisor_receipt_checks_fiscal_scope_units_formula_and_cutoff(facts):
    call = tool("difference", "gross_profit", ("AMD", 2025), ("AMD", 2024))
    receipt = execute_tool(call, facts, CUTOFF)
    assert len(receipt.values) == 1 and valid_receipt(call, receipt, CUTOFF)
    assert not valid_receipt(call, receipt, date(2025, 9, 1))
    assert not valid_receipt(call, receipt, CUTOFF, ("wrong-filing",))
    for patch in ({"unit": "%"}, {"formula": "A + B"}, {"value": Decimal(0)}):
        altered = receipt.model_copy(update={"values": [receipt.values[0].model_copy(update=patch)]})
        assert not valid_receipt(call, altered, CUTOFF)


def test_actual_period_currency_cutoff_and_amendment(facts):
    call = tool("lookup", "gross_profit", ("NVDA", 2025))
    assert not execute_tool(call, facts, date(2025, 2, 25)).values
    result, = execute_tool(call, facts, date(2025, 2, 26)).values
    fact, = result.operands
    assert (result.value, result.unit, fact.end, fact.scale) == (
        97_858_000_000, "USD", date(2025, 1, 26), 6,
    )
    assert fact.anchor and fact.accession
    rev = tool("lookup", "revenue", ("AMD", 2025))
    amendment = ("AMD_FY2025_A_0000002488-26-000021",)
    assert not execute_tool(rev, facts, CUTOFF, amendment).values
    original, = execute_tool(rev, facts, CUTOFF, ("AMD_FY2025",)).values
    assert original.value == 34_639_000_000
    assert all(f.form == "10-K" for f in original.operands)


def test_filing_year_is_independent_of_actual_period_and_scale(facts):
    row, = execute_tool(tool("lookup", "revenue", ("MU", 2026)), facts, date(2026, 10, 9)).values
    fact, = row.operands
    assert (fact.end - fact.start).days == 370
    assert fact.value == Decimal(fact.displayed.replace(",", "")).scaleb(fact.scale)
    older, = execute_tool(
        tool("lookup", "revenue", ("AMD", 2024)), facts, CUTOFF, ("AMD_FY2025",),
    ).values
    assert older.value == 25_785_000_000 and older.operands[0].basis == "comparative_annual"


def test_contiguous_comparative_year_is_pinned_to_its_actual_filing(facts):
    call = tool("difference", "gross_profit", ("MU", 2024), ("MU", 2023))
    before = execute_tool(call, facts, date(2024, 10, 3), ("MU_FY2024",))
    after = execute_tool(call, facts, date(2024, 10, 4), ("MU_FY2024",))
    assert not before.values
    row, = after.values
    assert row.value == 7_029_000_000
    assert row.operands[1].end == date(2023, 8, 31)
    assert row.operands[1].basis == "comparative_annual"
    assert row.operands[1].document_id == "MU_FY2024"


def test_lookup_keeps_its_value_when_requested_comparative_fact_cannot_verify(facts):
    call = tool("lookup", "net_income", ("AMD", 2025))
    filings = ("AMD_FY2025",)
    receipt = execute_tool(call, facts, CUTOFF, filings, compare_previous=True)
    previous = receipt.previous
    assert previous and previous.fact_fy == 2024 and valid_receipt(
        call, receipt, CUTOFF, filings, compare_previous=True,
    )
    assert not valid_receipt(call, receipt, CUTOFF, filings)
    for patch in (
        {"currency": "EUR"}, {"document_hash": "wrong"}, {"accession": "wrong"},
        {"end": date(2024, 12, 27), "start": date(2023, 12, 31)}, {"filed": date(2026, 3, 2)},
    ):
        invalid = receipt.model_copy(update={"previous": previous.model_copy(update=patch)})
        assert not valid_receipt(call, invalid, CUTOFF, filings, compare_previous=True)
    conflict = previous.model_copy(update={"value": previous.value + 1, "anchor": "conflicting"})
    incomplete = execute_tool(call, [*facts, conflict], CUTOFF, filings, compare_previous=True)
    assert incomplete.previous is None and incomplete.values == receipt.values


def test_conflicts_are_not_resolved_by_recency_and_formulas_preserve_sources(facts):
    call = tool("fcf", None, ("AMD", 2025))
    result, = execute_tool(call, facts, CUTOFF).values
    assert result.value == 6_735_000_000 and len(result.operands) == 2
    assert not execute_tool(tool("fcf", None, ("AMZN", 2025)), facts, CUTOFF).values
    cash = result.operands[0]
    # A later incompatible disclosure may be a restatement. Do not choose it implicitly.
    conflict = cash.model_copy(update={"basis": "amended_annual", "value": cash.value + 1})
    receipt = execute_tool(call, [*facts, conflict], CUTOFF)
    assert not receipt.values and "conflicting_eligible_disclosures" in receipt.missing[0]
    alternate_currency = result.operands[1].model_copy(update={"currency": "EUR"})
    mismatch = execute_tool(call, [cash, alternate_currency], CUTOFF)
    assert not mismatch.values and "incompatible_currency" in mismatch.missing[0]
    delta, = execute_tool(tool("difference", "revenue", ("AMD", 2025), ("AMD", 2024)), facts, CUTOFF).values
    assert delta.value == 8_854_000_000


def turn_for(question, *, sequence=1, conversation_id="session"):
    return ConversationTurn(
        id=f"turn-{sequence}", conversation_id=conversation_id, sequence=sequence,
        input=TurnInput(client_key=f"user-{sequence}", expected_revision=sequence - 1, raw_message=question),
        started_at="2026-03-01T00:00:00Z",
    )


class LocalResearch:
    def __init__(self, catalog, *, rejected_issuer=None):
        self.store = SimpleNamespace(catalog=lambda: catalog)
        self.config = SimpleNamespace(pipeline=PipelineConfig())
        self.queries = []
        self.plan = None
        self.rejected_issuer = rejected_issuer

    def __call__(self, prepared, turn, trace, control):
        self.queries.append(prepared.request.question)
        if prepared.explanation_only:
            self.plan = prepared.plan
            trace.data["runtime_evidence"] = [
                {"citation": f"E{i}", "document_id": f"{ticker}_FY2025"}
                for i, ticker in enumerate(("AMD", "MU"), 1)
            ]
            trace.data["generation"] = {"structured_answer": {
                "sections": [
                    {"need_id": "n1", "status": "supported", "answer": (
                        "合并营收为346.39亿美元[E1]。报告归因于产品组合改善[E1]。"
                    ), "missing_evidence": ["未披露未要求的市场份额"]},
                    {"need_id": "n2", "status": "supported", "answer": (
                        f"报告归因于制造成本降低[{'E1' if self.rejected_issuer else 'E2'}]。"
                    ), "missing_evidence": []},
                ],
                "limitations": ["未披露要求范围外的分部资料"],
            }}
        return TurnResult(outcome="answered", answer="Fixed filing explanation.", route="retrieve_full")


@pytest.mark.parametrize("mode", (
    "independent", "dependent", "fused", "wrong_year", "unsupported_metric", "select", "select_unclear", "change",
    "change_no_prior",
))
def test_model_supervisor_routes_scoped_tasks_and_reuses_the_plan(mode, filings, facts, monkeypatch, tmp_path):
    import finrag.financial.workflow as flow

    monkeypatch.setattr(flow, "ROOT", tmp_path)
    selects = mode in {"select", "select_unclear"}
    numeric = "AMD FY2025 和 FY2024 营收怎么看差别" if selects else "AMD FY2025 这一年卖了多少钱"
    change = mode in {"change", "change_no_prior"}
    qualitative = "Can you explain the change" if change else "年报对出口许可证披露了哪些限制"
    question = f"{numeric}？{qualitative}？"
    receipt = {
        "intent": {"question": question, "tickers": ["AMD"], "fact_years": [2025],
                   "metric": "revenue", "business_scope": "consolidated"},
        "retained_result_ids": [],
        "research": {
            "action": "retrieve", "as_of": CUTOFF.isoformat(), "period_basis": "fact_fy",
            "companies": [{"ticker": "AMD", "source_mention": "AMD", "report_years": [2025]}],
            "needs": [{"id": "amount", "description": "Annual revenue", "source_quote": numeric},
                      {"id": "disclosure", "description": "Export license restrictions", "source_quote": qualitative}],
            "tasks": [
                {"id": "lookup", "need_ids": ["amount"], "tickers": ["AMD"],
                 "dense_queries": ["annual consolidated revenue"], "keywords": ["total net revenue"]},
                {"id": "risk", "need_ids": ["disclosure"], "tickers": ["AMD"],
                 "dense_queries": ["export licenses annual disclosure"], "keywords": ["license restrictions"]},
            ],
            "period_interpretation": "AMD FY2025 as requested",
            "temporal_scope": {"analysis_period": "FY2025", "source": "user_question",
                               "source_quote": "FY2025", "rationale": "Explicit fiscal year"},
        },
        "data": {
            "tool": {"operation": "lookup", "metric": "revenue",
                     "targets": [{"ticker": "AMD", "year": 2024 if mode == "wrong_year" else 2025}]},
            "need_ids": ["amount"], "research_depends_on_data": mode == "dependent",
        },
    }
    if mode == "fused":
        receipt["research"]["tasks"] = [{
            "id": "combined", "need_ids": ["amount", "disclosure"], "tickers": ["AMD"],
            "dense_queries": ["revenue, license restrictions"], "keywords": ["annual disclosures"],
        }]
    if mode == "unsupported_metric":
        receipt["data"]["tool"]["metric"] = "operating_income"
    if selects:
        receipt["intent"]["fact_years"] = [2025, 2024]
        receipt["research"]["companies"][0]["report_years"] = [2025, 2024]
        receipt["data"]["tool"]["targets"].append({"ticker": "AMD", "year": 2024})
        receipt["data"]["alternate"] = {**receipt["data"]["tool"], "operation": "difference"}
    delegates = mode not in {"wrong_year", "unsupported_metric", "select_unclear"}
    events = []

    def generate(messages, **kwargs):
        events.append(kwargs["purpose"])
        if kwargs["purpose"] == "data_tool_selection":
            return {"answer": json.dumps({"selection": "alternate" if mode == "select" else "unclear"}),
                    "finish_reason": "stop"}
        assert kwargs["purpose"] == "supervisor_planning" and "response_contract" in messages[1]["content"]
        return {"answer": json.dumps(receipt), "finish_reason": "stop"}

    class Research:
        config = load_config(ROOT / "configs/conversation-memory-evaluation.json")
        store = SimpleNamespace(catalog=lambda: Catalog(filings))
        model = SimpleNamespace(generate=generate)

        def __call__(self, prepared, turn, trace, control):
            events.append("research")
            assert prepared.supervisor_resolution is not None
            assert prepared.explanation_only == delegates
            plan = prepared.supervisor_resolution.research
            assert [need.id for need in plan.needs] == (
                ["disclosure"] if delegates else ["amount", "disclosure"]
            )
            if mode == "fused":
                assert plan.tasks[0].dense_queries == ["AMD FY2025 Export license restrictions"]
            trace.data["runtime_evidence"] = [{"citation": "E1", "document_id": "AMD_FY2025"}]
            trace.data["generation"] = {"structured_answer": {"sections": [{
                "need_id": "disclosure", "status": "supported", "answer": "报告披露许可证限制[E1]。",
            }]}}
            return TurnResult(outcome="answered", answer="报告披露许可证限制[E1]。")

    def read(*_):
        events.append("data")
        return [fact for fact in facts if fact.fact_fy != 2024] if mode == "change_no_prior" else facts

    executor = FinancialTurnExecutor(Research(), supervised=True, parallel_reader=read)
    monkeypatch.setattr(executor, "read", read)
    conversation = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    turn = turn_for(question)
    prepared = prepare_research_turn(conversation, turn, [])
    trace, control = Trace(turn.id, {}), RunControl("run", RunPolicy(), provider_calls_enabled=False)
    from finrag.agent.policy import bind_control

    with bind_control(control):
        result = executor(prepared, turn, trace, control)
    stages = {stage["name"]: stage for stage in trace.data["stages"]}
    assert control.provider_calls == 0 and control.model_calls == (2 if selects else 1)
    assert result.outcome == ("partial_answer" if mode == "change_no_prior" else "answered")
    assert events.count("supervisor_planning") == events.count("research") == 1
    if not delegates:
        assert "data" not in events
        assert stages["supervisor"]["outputs"]["route"] == (
            "data_then_research" if selects else "research"
        )
    else:
        assert ("8,854" if selects else "34,639") in result.answer and "许可证限制" in result.answer
        assert stages["supervisor"]["outputs"]["data_need_ids"] == ["amount"]
        assert stages["supervisor"]["outputs"]["schedule"] == (
            "serial" if mode == "dependent" or selects else "parallel"
        )
        if change:
            data = stages["financial_data"]
            assert data["inputs"]["compare_previous"] and events.count("data") == 1
            status = stages["financial_join"]["outputs"]["annual_amount_comparison"]
            if mode == "change":
                assert data["outputs"]["previous"]["fact_fy"] == 2024
                assert "合并营收较 FY2024增加" in result.answer and status == "source_verified"
            else:
                assert data["outputs"]["previous"] is None
                assert "上一财年比较金额未能核实" in result.answer and status == "unverified"
        else:
            assert stages["financial_data"]["outputs"]["previous"] is None
        if mode == "dependent":
            assert events == ["supervisor_planning", "data", "research"]


@pytest.mark.parametrize("choice", ("primary", "alternate", "unclear", "unregistered"))
def test_data_model_selects_only_offered_tools(choice):
    primary = tool("lookup", "revenue", ("AMD", 2025), ("AMD", 2024))
    alternate = tool("difference", "revenue", ("AMD", 2025), ("AMD", 2024))
    delegation = SimpleNamespace(objective="How much did revenue change?", task=primary, alternate=alternate)
    captured = []

    def generate(messages, **kwargs):
        captured.append(json.loads(messages[-1]["content"]))
        assert kwargs["purpose"] == "data_tool_selection" and kwargs["max_tokens"] == 96
        return {"answer": json.dumps({"selection": choice}), "finish_reason": "stop"}

    assert select_tool(delegation, SimpleNamespace(generate=generate)) == {
        "primary": primary, "alternate": alternate,
    }.get(choice)
    assert len(captured) == 1 and set(captured[0]) == {"objective", "primary", "alternate"}


@pytest.mark.parametrize("verdict,expected", [(["why"], {"why"}), (["outside"], set())])
def test_supervisor_coverage_review_cannot_promote_an_unassigned_need(verdict, expected):
    handoff = SimpleNamespace(plan=SimpleNamespace(needs=[
        Need(id="why", description="Disclosed drivers of a margin change", source_quote="Why did it change?"),
    ]))
    draft = {"structured_answer": {"sections": [
        {"need_id": "why", "missing_evidence": ["The exact contribution of each factor"]},
    ]}}

    def generate(messages, **kwargs):
        assert kwargs["purpose"] == "supervisor_coverage_review"
        data = json.loads(messages[1]["content"])
        assert data["review"][0]["cited_findings"].endswith("[E1]")
        return {"answer": json.dumps({"covered_need_ids": verdict}), "finish_reason": "stop"}

    assert review_coverage(
        "Why did it change?", handoff, draft, {"why": "The filing discloses higher costs[E1]"},
        ["why"], SimpleNamespace(generate=generate),
    ) == expected


@pytest.mark.parametrize("supervised", [False, True])
def test_opt_in_executor_binds_mixed_tasks_and_retains_a_source(supervised, filings, facts, monkeypatch):
    research = LocalResearch(Catalog(filings))
    executor = FinancialTurnExecutor(research, supervised=supervised)
    monkeypatch.setattr(executor, "read", lambda *_: facts)
    conversation = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    source = turn_for("AMD FY2025 合并营收是多少？")
    question = "AMD 和 MU FY2025 合并营收分别是多少，并解释管理层如何描述增长。"
    turn = turn_for(question, sequence=3)
    prepared = prepare_research_turn(conversation, turn, [], layered_baselines=True)
    resource = RunControl("run", RunPolicy(), provider_calls_enabled=False)
    trace = Trace(turn.id, {})
    result = executor(prepared, turn, trace, resource)
    assert result.outcome == "answered"
    assert all(amount in result.answer for amount in ("34,639", "37,378"))
    assert result.resolved_question == question and len(research.queries) == 1
    assert research.queries == [question]
    if supervised:
        assert [task.tickers for task in research.plan.tasks] == [["AMD"], ["MU"]]
        assert all("解释管理层" in need.source_quote for need in research.plan.needs)
        assert "产品组合改善[E1]" in result.answer and "制造成本降低[E2]" in result.answer
        assert not any(extra in result.answer for extra in ("346.39亿", "市场份额", "分部资料", "Fixed"))
        audit = trace.data["stages"][-1]["outputs"]["explanation_validation"]
        assert audit["discarded_data_value_sentences"] == 1
        assert audit["accepted"] == ["n1", "n2"] and not audit["missing"]
    else:
        assert research.plan is None and "Fixed filing explanation." in result.answer
    assert resource.provider_calls == 0
    assert trace.data["stages"][-1]["outputs"]["financial_amount"] == "complete"
    finished = source.model_copy(update={
        "status": "completed",
        "result": TurnResult(outcome="answered", prompt_id="decimal-v1", resolved_intent={
            "question": source.input.raw_message, "tickers": ["AMD"], "fact_years": [2025],
            "metric": "revenue", "business_scope": "consolidated",
        }),
    })
    recall = turn_for("回到 AMD FY2024，按之前的口径。", sequence=4)
    prepared = prepare_research_turn(conversation, recall, [], layered_baselines=True)
    binding = choose_dispatch(prepared, recall, research.store.catalog(), lambda *_: [finished])
    assert binding.history == (source.id,) and binding.task.targets[0].year == 2024
    assert choose_dispatch(
        prepared, recall, research.store.catalog(),
        lambda *_: [finished.model_copy(update={"conversation_id": "other"})],
    ) is None
    correction = turn_for("我说错了，应该看研发费用。", sequence=2)
    correction = correction.model_copy(update={"status": "completed"})
    assert choose_dispatch(
        prepared, recall, research.store.catalog(), lambda *_: [finished, correction],
    ) is None


def test_explanation_join_rejects_wrong_issuer_and_keeps_data(filings, facts, monkeypatch):
    research = LocalResearch(Catalog(filings), rejected_issuer="MU")
    executor = FinancialTurnExecutor(research, supervised=True)
    monkeypatch.setattr(executor, "read", lambda *_: facts)
    conversation = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    turn = turn_for("AMD 和 MU FY2025 合并营收分别是多少，并解释管理层如何描述增长。")
    trace = Trace(turn.id, {})
    result = executor(
        prepare_research_turn(conversation, turn, []), turn, trace,
        RunControl("run", RunPolicy(), provider_calls_enabled=False),
    )
    assert result.outcome == "partial_answer"
    assert all(amount in result.answer for amount in ("34,639", "37,378"))
    assert "产品组合改善[E1]" in result.answer and "制造成本降低" not in result.answer
    assert "管理层解释：MU" in result.answer
    assert trace.data["stages"][-1]["outputs"]["explanation_validation"]["missing"] == ["n2"]


@pytest.mark.parametrize("extra, complete", [("", False), ("，并量化各因素贡献", True)])
def test_explanation_handoff_keeps_open_requirements_on_regular_path(filings, facts, monkeypatch, extra, complete):
    research = LocalResearch(Catalog(filings))
    executor = FinancialTurnExecutor(research, supervised=True)
    monkeypatch.setattr(executor, "read", lambda *_: facts if complete else [f for f in facts if f.ticker == "AMD"])
    conversation = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    question = f"AMD 和 MU FY2025 合并营收分别是多少，并解释管理层如何描述增长{extra}。"
    turn = turn_for(question)
    trace = Trace(turn.id, {})
    executor(
        prepare_research_turn(conversation, turn, []), turn, trace,
        RunControl("run", RunPolicy(), provider_calls_enabled=False),
    )
    assert research.queries == [question] and research.plan is None
    assert not any(s["inputs"].get("handoff") for s in trace.data["stages"] if s["name"] == "financial_research")


INDEPENDENT = "AMD FY2025 合并营收是多少，另请总结年报披露的出口限制风险。"
DEPENDENT = "AMD FY2025 合并营收是多少，并解释年报披露的营收变化原因。"


class ScopedResearch(LocalResearch):
    def __init__(self, catalog, before_response):
        super().__init__(catalog)
        self.before_response = before_response

    def __call__(self, prepared, turn, trace, control):
        self.before_response()
        self.queries.append(prepared.request.question)
        self.plan = prepared.plan
        assert prepared.explanation_only
        trace.data["runtime_evidence"] = [{"citation": "E1", "document_id": "AMD_FY2025"}]
        trace.data["generation"] = {"structured_answer": {"sections": [
            {"need_id": "n1", "status": "supported", "answer": "公司披露出口许可可能限制销售[E1]。"}
        ]}}
        return TurnResult(outcome="answered", answer="公司披露出口许可可能限制销售[E1]。", route="retrieve_full")


def scheduled_run(filings, facts, *, parallel, question=INDEPENDENT, data=lambda: None,
                  research=lambda: None, cancelled=lambda: False, clock=None):
    worker = ScopedResearch(Catalog(filings), research)

    def read(*_):
        if control := current_control():
            control.before_sql()
        data()
        return facts

    executor = FinancialTurnExecutor(worker, supervised=True, parallel_reader=read if parallel else None)
    executor.read = read
    conversation = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    turn = turn_for(question)
    trace = Trace(turn.id, {})
    clock_args = {"clock": clock} if clock else {}
    control = RunControl("run", RunPolicy(), cancelled=cancelled, provider_calls_enabled=False, **clock_args)
    result = executor(prepare_research_turn(conversation, turn, []), turn, trace, control)
    assert control.provider_calls == 0
    return result, trace, control


def test_independent_worker_overlap_keeps_single_join_and_identical_result(filings, facts):
    from datetime import datetime
    from threading import Barrier

    barrier = Barrier(2, timeout=2)
    serial, _, _ = scheduled_run(filings, facts, parallel=False)
    expected = serial.model_dump()
    concurrent, trace, control = scheduled_run(
        filings, facts, parallel=True, data=barrier.wait, research=barrier.wait,
    )
    assert concurrent.model_dump() == expected and concurrent.outcome == "answered"
    rows = trace.data["stages"]
    stages = {row["name"]: row for row in rows}
    dispatch = stages["supervisor"]["outputs"]
    assert dispatch["schedule"] == "parallel" and dispatch["research_dependencies"] == []
    assert dispatch["schedule_reason"] == "filing_disclosure_scope_known_before_data"
    left, right = stages["financial_data"], stages["financial_research"]
    assert left["parent_id"] == right["parent_id"] and left["operation_id"] != right["operation_id"]
    timestamp = datetime.fromisoformat
    assert max(timestamp(v["started_at"]) for v in (left, right)) < min(
        timestamp(v["ended_at"]) for v in (left, right)
    )
    assert control.sql_attempts == 2  # Catalog and prepaid Data read.
    assert sum(row["name"] == "financial_join" for row in rows) == 1


def test_dependent_research_starts_after_data_validation(filings, facts):
    order = []
    _, trace, _ = scheduled_run(
        filings, facts, parallel=True, question=DEPENDENT,
        data=lambda: order.append("data"), research=lambda: order.append("research"),
    )
    assert order == ["data", "research"]
    stages = {stage["name"]: stage for stage in trace.data["stages"]}
    assert stages["supervisor"]["outputs"]["schedule"] == "serial"
    assert stages["supervisor"]["outputs"]["research_dependencies"] == ["verified_receipt"]
    assert stages["financial_review_data"]["ended_at"] <= stages["financial_research"]["started_at"]


@pytest.mark.parametrize("timed_out", ["data", "research", "both"])
def test_independent_branch_timeout_preserves_only_surviving_deliverables(filings, facts, timed_out):
    def timeout():
        raise TimeoutError("offline injected")

    result, trace, _ = scheduled_run(
        filings, facts, parallel=True,
        data=timeout if timed_out in {"data", "both"} else lambda: None,
        research=timeout if timed_out in {"research", "both"} else lambda: None,
    )
    assert result.outcome == ("deadline_exceeded" if timed_out == "both" else "partial_answer")
    assert ("34,639" in result.answer) == (timed_out == "research")
    assert ("公司披露出口许可" in result.answer) == (timed_out == "data")
    assert "超时" in result.answer
    stages = {stage["name"]: stage for stage in trace.data["stages"]}
    workers = stages["financial_join"]["outputs"]["workers"]
    assert (workers["data"] == "timeout") == (timed_out in {"data", "both"})
    assert (workers["research"] == "timeout") == (timed_out in {"research", "both"})


@pytest.mark.parametrize("code", ["request_cancelled", "request_deadline_exceeded"])
def test_global_stop_cannot_be_delivered_as_partial(filings, facts, code):
    from threading import Event

    stop = Event()
    options = {"cancelled": stop.is_set} if code == "request_cancelled" else {
        "clock": lambda: 181 if stop.is_set() else 0,
    }
    with pytest.raises(PolicyStop, match=code):
        scheduled_run(filings, facts, parallel=True, data=stop.set, **options)


@pytest.mark.parametrize("amount", ["经营现金为139,514百万美元", "Total cash was $139.514 billion.", "现金为1395.14亿元"])
def test_data_ownership_detects_equivalent_unit_renderings(amount):
    assert repeats_amount(amount, ((Decimal(139514000000), "USD"),))
    assert not repeats_amount(amount, ((Decimal(139514), "USD"),))


def test_router_leaves_ambiguous_pairs_and_unsupported_requirements_to_legacy(filings):
    catalog = Catalog(filings)
    session = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    for message in (
        "AMD FY2025 和 MU FY2024 合并营收分别是多少？",
        "AMD FY2025 合并营收，以及净利润是多少？",
        "AMD FY2025 合并营收是多少，预测明天股价。",
    ):
        turn = turn_for(message)
        assert choose_dispatch(prepare_research_turn(session, turn, []), turn, catalog) is None
    pending = PendingClarification(
        id="pending", originating_turn_id="turn-1", scope_revision=1,
        unresolved_fields=["scope"], question="请明确要比较的口径。",
    )
    session = session.model_copy(update={"revision": 1, "pending": pending})
    turn = turn_for("AMD FY2025 合并营收是多少？", sequence=2)
    turn.input.clarification_id = pending.id
    prepared = prepare_research_turn(session, turn, [])
    assert prepared.planning_context.pending_clarification == pending
    assert choose_dispatch(prepared, turn, catalog) is None


def test_supervisor_plans_natural_comparison_and_keeps_node_receipts(filings, facts, monkeypatch):
    research = LocalResearch(Catalog(filings, [{"ticker": "MU", "aliases": ["美光"]}]))
    executor = FinancialTurnExecutor(research, supervised=True)
    monkeypatch.setattr(executor, "read", lambda *_: facts)
    session = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=date(2026, 11, 18))
    turn = turn_for("美光 FY25 和 FY26 的期末库存是变多了吗？")
    prepared = prepare_research_turn(session, turn, [])
    trace = Trace(turn.id, {})
    control = RunControl("run", RunPolicy(), provider_calls_enabled=False)
    result = executor(prepared, turn, trace, control)
    assert result.outcome == "answered" and "2,017" in result.answer and not research.queries
    stages = {stage["name"]: stage for stage in trace.data["stages"]}
    assert list(stages) == [
        "financial_plan", "supervisor", "financial_data", "financial_review_data", "financial_join",
    ]
    assert stages["financial_plan"]["outputs"]["financial"]["operation"] == "difference"
    assert stages["supervisor"]["state_after"]["route"] == "data"
    assert stages["financial_data"]["state_after"]["receipt"]["verified_results"] == 1
    assert stages["financial_review_data"]["outputs"]["receipt_valid"]
    assert "8,355" in result.answer and "10,372" in result.answer and result.resolved_intent.unit == "USD millions"
    assert stages["financial_join"]["state_after"]["result"]["outcome"] == "answered"
    assert {"plan", "dispatch", "data", "research", "join"} <= compile_supervisor().get_graph().nodes.keys()
    assert not control.provider_calls


def test_supervisor_inherits_single_issuer_then_converts_verified_lookup(filings, facts, monkeypatch):
    research = LocalResearch(Catalog(filings))
    executor = FinancialTurnExecutor(research, supervised=True)
    monkeypatch.setattr(executor, "read", lambda *_: facts)
    session = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    anchor = turn_for("AMD FY2025 Embedded 收入多少？").model_copy(update={
        "status": "completed",
        "result": TurnResult(outcome="answered", answer="Verified segment answer", resolved_intent={
            "question": "AMD FY2025 Embedded 收入多少？", "tickers": ["AMD"], "business_scope": "Embedded",
        }),
    })
    second = turn_for("合并总收入先放一行。只给 FY25。", sequence=2)
    trace = Trace(second.id, {})
    result = executor(
        prepare_research_turn(session, second, [anchor]), second, trace,
        RunControl("run", RunPolicy(), provider_calls_enabled=False),
    )
    assert "34,639" in result.answer and result.resolved_intent.history_source_turn_ids == [anchor.id]
    assert result.resolved_intent.business_scope == "consolidated"
    committed = second.model_copy(update={"status": "completed", "result": result.model_copy(
        update={"disclosure_as_of": CUTOFF},
    )})
    third = turn_for("如果换成十亿美元？", sequence=3)
    converted = executor(
        prepare_research_turn(session, third, [committed, anchor]), third, Trace(third.id, {}),
        RunControl("run", RunPolicy(), provider_calls_enabled=False),
    )
    assert "34.639" in converted.answer and converted.resolved_intent.unit == "USD billions"
    assert converted.source_turn_ids == [second.id] and not research.queries


def test_supervisor_uses_legacy_evidence_if_natural_task_lacks_eligible_fact(filings, facts, monkeypatch):
    research = LocalResearch(Catalog(filings))
    executor = FinancialTurnExecutor(research, supervised=True)
    monkeypatch.setattr(executor, "read", lambda *_: [f for f in facts if f.fact_fy != 2023])
    session = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    turn = turn_for("MU 从 FY23 到 FY24 毛利多了多少？")
    trace = Trace(turn.id, {})
    result = executor(
        prepare_research_turn(session, turn, []), turn, trace,
        RunControl("run", RunPolicy(), provider_calls_enabled=False),
    )
    assert result.outcome == "answered" and result.answer == "Fixed filing explanation."
    assert trace.data["stages"][-1]["outputs"]["financial_amount"] == "research_fallback"


@pytest.mark.skipif(os.getenv("FINRAG_FINANCIAL_INTEGRATION") != "1", reason="requires published financial facts")
@pytest.mark.parametrize("workflow", ["tools", "supervisor"])
def test_conversation_endpoint_round_trip_is_provider_free(workflow, tmp_path, monkeypatch):
    change_request = "AMD FY2025 合并营收是多少，管理层如何解释变化？"

    class FixedSupervisorModel:
        def generate(self, messages, *, purpose, **kwargs):
            question = json.loads(messages[-1]["content"])["request"]["question"]
            assert purpose == "supervisor_planning" and question in {INDEPENDENT, change_request}
            amount, _, disclosure = question.partition("，")
            objective = "Drivers of annual revenue change" if question == change_request else "Export control disclosure"
            proposal = {
                "intent": {"question": question, "tickers": ["AMD"], "fact_years": [2025],
                           "metric": "revenue", "business_scope": "consolidated"},
                "retained_result_ids": [],
                "research": {
                    "action": "retrieve", "as_of": CUTOFF.isoformat(), "period_basis": "report_fy",
                    "companies": [{"ticker": "AMD", "source_mention": "AMD", "report_years": [2025]}],
                    "needs": [
                        {"id": "n0", "description": "Consolidated revenue", "source_quote": amount},
                        {"id": "n1", "description": objective, "source_quote": disclosure},
                    ],
                    "tasks": [
                        {"id": "t0", "need_ids": ["n0"], "tickers": ["AMD"],
                         "dense_queries": ["AMD consolidated net revenue"], "keywords": ["net revenue"]},
                        {"id": "t1", "need_ids": ["n1"], "tickers": ["AMD"],
                         "dense_queries": [f"AMD {objective}"], "keywords": [objective]},
                    ],
                    "period_interpretation": "Explicit report year",
                    "temporal_scope": {"analysis_period": "FY2025", "source": "user_question",
                                       "source_quote": "FY2025", "rationale": "Explicit filing year"},
                },
                # The conservative verified parser can fill in a missing optional assignment.
                "data": None,
            }
            return {"answer": json.dumps(proposal), "finish_reason": "stop"}

    @contextmanager
    def no_provider(config, **kwargs):
        with resources(config, models=False) as (store, _, _, _):
            yield store, FixedSupervisorModel(), None, None

    monkeypatch.setattr("finrag.serving.conversation_api.resources", no_provider)
    monkeypatch.setattr("finrag.financial.workflow.ROOT", tmp_path)
    config = load_config(ROOT / "configs/conversation-memory-evaluation.json")
    dsn = settings().database_url.get_secret_value()
    repo = ConversationRepository(dsn, "finrag_conversations_t" + uuid4().hex)
    app = create_app(config, conversation_factory=live_factory(
        dsn, tmp_path, config, repo.schema, financial_workflow=workflow,
    ), conversation_live=True)
    try:
        repo.setup()
        with TestClient(app) as client:
            created = client.post("/conversations", json={"as_of": str(CUTOFF)}).json()
            path = f"/conversations/{created['id']}"
            payload = {"client_key": "test", "expected_revision": 0, "raw_message": "AMD FY2025 合并营收是多少？"}
            response = client.post(f"{path}/turns/stream", json=payload)
            assert response.status_code == 200 and "34,639" in response.text
            snapshot = client.get(path).json()
            result = snapshot["turns"][0]["result"]
            assert snapshot["conversation"]["revision"] == 1
            assert result["usage"]["provider_calls"] == 0
            assert ("supervisor" if workflow == "supervisor" else "financial_tool_route") in response.text
            if workflow == "supervisor":
                followup = {"client_key": "scale", "expected_revision": 1, "raw_message": "如果换成十亿美元？"}
                response = client.post(f"{path}/turns/stream", json=followup)
                assert response.status_code == 200 and "34.639" in response.text
                snapshot = client.get(path).json()
                result = snapshot["turns"][1]["result"]
                assert snapshot["conversation"]["revision"] == 2 and result["usage"]["provider_calls"] == 0
                assert result["resolved_intent"]["history_source_turn_ids"] == [snapshot["turns"][0]["id"]]
                assert "financial_plan" in response.text

                def fixed_disclosure(self, prepared, turn, trace, control):
                    assert prepared.supervisor_resolution is not None
                    prepared = replace(prepared, plan=prepared.supervisor_resolution.research)
                    return ScopedResearch(self.store.catalog(), lambda: None)(prepared, turn, trace, control)

                monkeypatch.setattr("finrag.agent.conversation.ExistingTurnExecutor.__call__", fixed_disclosure)
                response = client.post(f"{path}/turns/stream", json={
                    "client_key": "mixed", "expected_revision": 2, "raw_message": INDEPENDENT,
                })
                assert response.status_code == 200 and "filing_disclosure_scope_known_before_data" in response.text
                snapshot = client.get(path).json()
                assert snapshot["conversation"]["revision"] == 3
                result = snapshot["turns"][2]["result"]
                assert result["outcome"] == "answered" and result["usage"]["provider_calls"] == 0
                assert "34,639" in result["answer"] and "公司披露出口许可" in result["answer"]
                assert "accepted_verified_tool_fallback" in response.text
                response = client.post(f"{path}/turns/stream", json={
                    "client_key": "change", "expected_revision": 3, "raw_message": change_request,
                })
                snapshot = client.get(path).json()
                result = snapshot["turns"][3]["result"]
                assert response.status_code == 200 and snapshot["conversation"]["revision"] == 4
                assert result["outcome"] == "answered" and result["usage"]["provider_calls"] == 0
                assert "34,639" in result["answer"] and "合并营收较 FY2024增加" in result["answer"]
                assert "annual_amount_comparison" in response.text
    finally:
        repo.connection.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(repo.schema)))
        repo.close()
