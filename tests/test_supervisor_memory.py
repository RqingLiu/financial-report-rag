"""No provider clients. Exercise the real Supervisor validator and memory boundaries."""

import json
from datetime import date
from types import SimpleNamespace as NS

import pytest

from finrag.agent.conversation import prepare_research_turn
from finrag.agent.conversation_history import HistoryRecovery
from finrag.agent.conversation_planning import clarification_plan
from finrag.agent.nodes import research_input
from finrag.agent.planner import Catalog, Request
from finrag.agent.policy import RunControl, RunPolicy
from finrag.agent.state import Conversation, ConversationTurn, TurnInput
from finrag.answering.generation import answer_messages
from finrag.core.models import Filing
from finrag.core.tracing import Trace
from finrag.financial import workflow
from finrag.financial.explanation import focus_guidance
from finrag.financial.supervisor_skill import HistoryLookup
from finrag.serving.resources import load_config

AS_OF = date(2026, 3, 1)


def turn(n, message):
    return ConversationTurn(
        id=f"t{n}",
        conversation_id="test",
        sequence=n,
        started_at="now",
        status="completed",
        input=TurnInput(client_key=f"k{n}", expected_revision=n - 1, raw_message=message),
    )


def work_for(tmp_path, monkeypatch, question, previous=(), replies=()):
    config = load_config(workflow.ROOT / "configs/conversation-memory-evaluation.json")
    monkeypatch.setattr(workflow, "ROOT", tmp_path)
    company = Filing(
        id="original",
        ticker="ACME",
        cik=321,
        fiscal_year=2024,
        accession="123",
        form="10-K",
        period_end="2024-12-31",
        filed_at="2025-03-10",
        source_url="https://example.test",
    )
    catalog = Catalog([company, company.model_copy(update={"id": "revision", "form": "10-K/A"})])
    calls = []

    def generate(messages, **kwargs):
        calls.append((kwargs["purpose"], json.loads(messages[-1]["content"])))
        return {"answer": json.dumps(replies[len(calls) - 1]), "finish_reason": "stop"}

    current = turn(len(previous) + 1, question)
    session = Conversation(id="test", owner_id="owner", created_at="now", default_as_of=AS_OF)
    prep = prepare_research_turn(session, current, list(previous))
    recovery = HistoryRecovery(
        "window", current, tuple(previous), lambda *_: pytest.fail("unexpected archive read")
    )
    legacy = NS(
        model=NS(generate=generate),
        config=config,
        history_recovery=recovery,
        store=NS(catalog=lambda: catalog),
    )
    work = workflow.Work(
        workflow.FinancialTurnExecutor(legacy, supervised=True),
        prep,
        current,
        Trace(current.id, {}),
        RunControl("test", RunPolicy(), provider_calls_enabled=False),
        catalog,
    )
    return work, calls


def lookup(quote, **overrides):
    return HistoryLookup.model_validate(
        {
            "field": "scope",
            "topic": "warranty",
            "ticker": "ACME",
            "quote": quote,
            "recent_anchor_id": "t1",
        }
        | overrides
    )


def proposal(question, *, history=None, anchor=None):
    if history:
        value = clarification_plan(
            Request(question=question, as_of=AS_OF), ["Which definition?"], "confirm"
        )
        value = value.model_dump(mode="json")
    else:
        value = {
            "intent": {
                "question": question,
                "tickers": ["ACME"],
                "fact_years": [2024],
                "history_source_turn_ids": [anchor] if anchor else [],
            },
            "retained_result_ids": [],
            "research": {
                "action": "retrieve",
                "as_of": str(AS_OF),
                "period_basis": "report_fy",
                "period_interpretation": "user FY",
                "companies": [{"ticker": "ACME", "source_mention": "ACME", "report_years": [2024]}],
                "needs": [
                    {"id": "n", "description": "Warranty recognition", "source_quote": question}
                ],
                "tasks": [
                    {
                        "id": "task",
                        "tickers": ["ACME"],
                        "need_ids": ["n"],
                        "dense_queries": ["warranty"],
                        "keywords": ["warranty"],
                    }
                ],
                "temporal_scope": {
                    "analysis_period": "FY2024",
                    "source": "user_question",
                    "source_quote": "FY2024",
                    "rationale": "user FY",
                },
            },
        }
    return dict(
        value,
        data=None,
        execution={
            "filings": [],
            "metric_quote": "",
            "operation_quote": "",
            "values_for": [],
            "cutoff_quote": "",
            "refusal": None,
            "history": history,
        },
    )


@pytest.mark.parametrize(
    "wording", ["一开始提交的版本", "最早公开的文件", "as originally filed", "earlier edition"]
)
def test_self_contained_filing_question_enters_supervisor(tmp_path, monkeypatch, wording):
    q = f"ACME FY2024 {wording} 的保修条款是什么？"
    work, calls = work_for(tmp_path, monkeypatch, q, replies=[proposal(q)])
    assert workflow.use_supervisor_model(work, None, None)
    update, _, event = workflow.propose_tasks(work, work.prepared.request)
    assert update["supervisor_resolution"].research.action == "retrieve"
    assert [c[0] for c in calls] == ["supervisor_planning"]
    assert "history_resolution" not in event


@pytest.mark.parametrize(
    "fault", ["none", "invented_quote", "wrong_company", "wrong_id", "repeat", "lost", "db_error"]
)
def test_bounded_supervisor_history(tmp_path, monkeypatch, fault):
    quote = "按咱们约定的解释"
    q = f"ACME FY2024 {quote}讲讲保修条款"
    old = turn(1, "ACME warranty means the standard warranty only.")
    need = lookup(quote).model_dump()
    need.update(
        {
            "invented_quote": {"quote": "not supplied"},
            "wrong_company": {"ticker": "OTHER"},
            "wrong_id": {"recent_anchor_id": "alien"},
        }.get(fault, {})
    )
    start = proposal(q, history=need)
    after = start if fault == "repeat" else proposal(q, anchor=None if fault == "lost" else old.id)
    work, calls = work_for(tmp_path, monkeypatch, q, [old], [start, after])
    if fault == "db_error":

        def unavailable(*args):
            raise workflow.Error("private error details")

        monkeypatch.setattr(HistoryRecovery, "recover", unavailable)
    update, delegation, event = workflow.propose_tasks(work, work.prepared.request)
    assert delegation is None
    assert [c[0] for c in calls] == ["supervisor_planning"] * (
        2 if fault in {"none", "repeat", "lost"} else 1
    )
    assert event["history_resolution"]["continued"] == (len(calls) == 2)
    if fault == "db_error":
        assert event["history_resolution"]["reason"] == "history_read_unavailable"
        assert "private error details" not in str(event)
    if len(calls) == 2:
        assert calls[-1][1]["conversation"]["required_history_turn_id"] == old.id
    assert update["supervisor_resolution"].research.action == (
        "retrieve" if fault == "none" else "clarify"
    )


@pytest.mark.parametrize("focus", ["drivers", "entities"])
def test_writer_uses_original_objective_without_broadening_other_needs(focus):
    search = "speculative expansion"
    asks = [
        {"id": "n", "description": search, "source_quote": "requested disclosure"},
        {
            "id": "extra",
            "description": "conditions and offsets",
            "source_quote": "include exceptions",
        },
    ]
    data = {
        "inputs": {
            "original_question": "unrelated Data amounts",
            "as_of": str(AS_OF),
            "confirmed_context": {},
            "reading_context": "",
        },
        "runtime_evidence": [],
        "plan": {"needs": asks, "tasks": [{"keywords": [search]}]},
    }
    plan = NS(needs=[NS(**n) for n in asks])
    ctx = NS(data=data, explanation_only=True)
    assert search in research_input(ctx, plan)["inputs"]["original_question"]
    f = {"n": focus}
    writer = research_input(ctx, plan, writer_focus=f)
    msg = answer_messages(writer, system_prompt=focus_guidance(f))
    payload = json.loads(msg[-1]["content"])
    assert search not in msg[-1]["content"] and "unrelated Data amounts" not in msg[-1]["content"]
    assert payload["plan"]["needs"][0]["focus"] == focus and focus in msg[0]["content"]
    assert payload["plan"]["needs"][1] == asks[1] and asks[0]["description"] == search


@pytest.mark.parametrize("mode", ["summary", "window", "foreign", "forged", "later_correction"])
def test_supervisor_only_requests_archive_for_unresolved_history(tmp_path, monkeypatch, mode):
    quote = "按咱们约定的解释"
    q = f"ACME FY2024 {quote}讲讲保修条款"
    anchor = turn(1, "ACME warranty means the standard warranty only.")
    recent = [
        turn(2, "a different topic"),
        turn(3, "ACME 我说错了" if mode == "later_correction" else "sales"),
    ]
    need = lookup(quote, recent_anchor_id=None).model_dump()
    start = proposal(q, history=need)
    receipt = {
        "through_sequence": 1,
        "anchors": [
            {
                "turn_id": anchor.id,
                "topic": "warranty",
                "ticker": "ACME",
                "field": "scope",
                "excerpt": "invented" if mode == "forged" else anchor.input.raw_message,
            }
        ],
    }
    work, calls = work_for(
        tmp_path, monkeypatch, q, [anchor, *recent], [start, receipt, proposal(q, anchor=anchor.id)]
    )
    visits = []

    def read(boundary, limit):
        visits.append((boundary, limit))
        return (
            [anchor.model_copy(update={"conversation_id": "other"})]
            if mode == "foreign"
            else [anchor]
        )

    work.executor.legacy.history_recovery = HistoryRecovery(
        "window" if mode == "window" else "summary", work.turn, tuple(recent), read
    )
    result, _, audit = workflow.propose_tasks(work, work.prepared.request)
    assert len(visits) == (0 if mode == "window" else 1)
    assert result["supervisor_resolution"].research.action == (
        "retrieve" if mode == "summary" else "clarify"
    )
    assert audit["history_resolution"]["continued"] == (mode == "summary")
    assert len(calls) == (1 if mode in {"window", "foreign"} else 3 if mode == "summary" else 2)
    if mode == "summary":
        assert calls[-1][1]["conversation"]["archived_user"]["turn_id"] == anchor.id


def test_no_previous_turn_cannot_authorize_history(tmp_path, monkeypatch):
    q = "按约定的口径给我解释 ACME 的保修。"
    start = proposal(q, history=lookup("约定的口径").model_dump())
    work, calls = work_for(tmp_path, monkeypatch, q, replies=[start])
    update, _, event = workflow.propose_tasks(work, work.prepared.request)
    assert event["history_resolution"]["reason"] == "history_anchor_unavailable"
    assert update["supervisor_resolution"].research.action == "clarify" and len(calls) == 1


@pytest.mark.parametrize("compact", [True, False])
def test_explanation_referent_is_private_and_bound_per_issuer(compact):
    request = Request(question="List annual values and explain each change.", as_of=AS_OF)
    focus = {"a": "drivers", "b": "drivers", "c": "entities"}
    scoped = request.with_research_focus(focus, metric="operating_cash_flow")
    assert request._research_metric is None and scoped.model_dump() == request.model_dump()
    assert scoped.with_research_focus({"c": "entities"}, metric="revenue")._research_metric is None
    needs = [{"id": k, "description": "expanded search", "source_quote": "explain each change" if k != "c"
              else "identify suppliers"} for k in focus]
    tasks = [{"need_ids": ["b"], "tickers": ["BETA"]}, {"need_ids": ["c", "a"], "tickers": ["ALPHA"]}]
    data = {"inputs": {"as_of": str(AS_OF), "original_question": request.question, "confirmed_context": {},
                       "reading_context": ""}, "plan": {"needs": needs, "tasks": tasks},
            "calculation_results": ["123 million"], "runtime_evidence": []}
    worker = research_input(NS(data=data, explanation_only=True), NS(needs=[NS(**n) for n in needs]),
                            writer_focus=scoped._research_focus, reference_metric=scoped._research_metric)
    content = answer_messages(worker, compact_payload=compact)[1]["content"]
    payload = json.loads(content)
    assert payload["question"] == "explain each change；identify suppliers"
    first, second, third = payload["plan"]["needs"]
    assert first["issuers"] == ["ALPHA"] and second["issuers"] == ["BETA"]
    assert first["reference_metric"] == second["reference_metric"] == "operating_cash_flow"
    assert "reference_metric" not in third
    assert "expanded search" not in content and "123 million" not in content
    assert "issuers" not in needs[0]


@pytest.mark.parametrize("focus", [{}, {"a": "drivers", "b": "drivers"}])
def test_writer_keeps_distinct_subjects_with_the_same_disclosure_quote(focus):
    quote = "两种业务的增长分别来自什么？"
    needs = [{"id": k, "source_quote": quote, "description": name}
             for k, name in (("a", "Service contracts"), ("b", "Hardware"))]
    data = {
        "inputs": {"original_question": "How much revenue? " + quote},
        "plan": {"needs": needs, "tasks": [{"need_ids": ["a", "b"], "tickers": ["NEWCO"]}]},
    }
    ctx = NS(data=data, explanation_only=True)
    plan = NS(needs=[NS(**n) for n in needs])
    writer = research_input(ctx, plan, writer_focus=focus)
    assert writer["inputs"]["original_question"] == quote
    assert [n["description"] for n in writer["plan"]["needs"]] == ["Service contracts", "Hardware"]
    assert "Service contracts" in research_input(ctx, plan)["inputs"]["original_question"]
    assert "focus" not in needs[0]


@pytest.mark.parametrize("fault", ["none", "switched", "foreign", "stale_date", "gap", "failed"])
def test_origin_read_is_bounded_and_cannot_cross_topics(tmp_path, monkeypatch, fault):
    from finrag.agent.state import TurnResult

    rows = [turn(n, f"user input {n}") for n in range(1, 6)]
    rows[0].result = TurnResult(
        route="financial_tools", answer="assistant text must not be forwarded",
        outcome="answered", disclosure_as_of=AS_OF,
    )
    work, _ = work_for(tmp_path, monkeypatch, "Go back to the first turn.", rows[-2:])
    if fault == "switched":
        rows[1].input.interaction = "topic_switch"
    if fault == "foreign":
        rows[0].conversation_id = "other"
    if fault == "stale_date":
        rows[0].result.disclosure_as_of = date(2024, 12, 31)
    if fault == "gap":
        rows.pop(2)
    if fault == "failed":
        rows[0].result.error_code = "unverified"
    work.turn.sequence = 6
    work.executor.read_older = lambda before, limit: rows[:limit]
    context = workflow.opening_context(work, work.prepared.request, work.prepared.planning_context)
    if fault == "none":
        assert context.archived_user.question == rows[0].input.raw_message
        assert "assistant text" not in context.model_dump_json()
    else:
        assert not context.archived_user


@pytest.mark.parametrize("fault", ["none", "negation", "other_metric", "wrong_year", "version", "interrupted"])
def test_save_single_column_for_future_comparisons(tmp_path, monkeypatch, fault):
    from finrag.agent.comparison_memory import comparison_after_turn
    from finrag.agent.state import TurnResult

    message = "ACME FY2024 annual report. Save FY2022 consolidated revenue as the baseline."
    if fault == "negation":
        message = message.replace("Save", "Do not save")
    work, _ = work_for(tmp_path, monkeypatch, message)
    result = TurnResult(
        route="financial_tools", prompt_id="decimal-v1", answer="Amount not retained",
        outcome="answered", disclosure_as_of=AS_OF,
        report_document_ids=["original", "revision"] if fault == "version" else ["original"],
        resolved_intent={"question": message, "tickers": ["ACME"], "business_scope": "consolidated",
                         "fact_years": [2021 if fault == "wrong_year" else 2022],
                         "metric": "net_income" if fault == "other_metric" else "revenue"},
    )
    workflow.record_report_basis(work, result)
    saved = comparison_after_turn(None, work.turn, result, interrupted=fault == "interrupted")
    if fault == "none":
        assert saved.basis.base_fiscal_year == 2022 and saved.basis.source_document_id == "original"
        assert "Amount" not in saved.model_dump_json()
    else:
        assert saved is None


@pytest.mark.parametrize("case", ["exact", "shift", "wrong_issuer", "omitted_source", "wrong_edition", "clarify"])
def test_scope_repair_may_only_change_unconfirmed_fields(tmp_path, monkeypatch, case):
    from finrag.agent.conversation_planning import (
        ConversationPlan,
        grounded_retry_scope,
        preserves_retry_scope,
    )
    from finrag.agent.state import TurnResult

    previous = turn(1, "Show ACME FY2024 gross profit and warranty provisions.")
    previous.result = TurnResult(
        route="financial_tools", outcome="answered", disclosure_as_of=AS_OF,
        answer="Not for reuse", report_document_ids=["original"],
        resolved_intent={"question": previous.input.raw_message, "tickers": ["ACME"],
                         "fact_years": [2024], "business_scope": "consolidated", "metric": "gross_profit"},
    )
    work, _ = work_for(tmp_path, monkeypatch, "For that year, what changed?", [previous])
    request = work.prepared.request
    ctx = workflow.with_verified_order(work, request, work.prepared.planning_context)
    raw = proposal(request.question, anchor=previous.id)
    plan = ConversationPlan.model_validate({k: raw[k] for k in ("intent", "research", "retained_result_ids")})
    locked = grounded_retry_scope(plan, request, ctx, work.catalog)
    assert locked == {"tickers": ["ACME"], "reports": [("ACME", 2024)],
                      "fact_years": [2024], "source_turn_id": previous.id}
    if case == "shift":
        plan.intent.fact_years.append(2023)
    elif case == "wrong_issuer":
        plan.intent.tickers = ["ALT"]
    elif case == "omitted_source":
        plan.intent.history_source_turn_ids = []
    elif case == "wrong_edition":
        plan.research.companies[0].report_years = [2023]
    elif case == "clarify":
        plan = clarification_plan(request, ["Which estimate?"], "ambiguous")
    assert preserves_retry_scope(plan, locked) == (case in {"exact", "clarify"})


@pytest.mark.parametrize("case", ["exact", "different_session", "later_cutoff", "different_metric",
                                  "unsupported_unit", "extra_request", "reverse", "stale", "uncommitted"])
def test_saved_column_uses_original_source_only(tmp_path, monkeypatch, case):
    from finrag.agent.state import ComparisonBasis, SavedComparison, TurnResult
    from finrag.financial.followup import saved_column_delta

    basis = ComparisonBasis(
        ticker="ACME", business_scope="consolidated", metric="gross_profit", presentation="reported",
        base_fiscal_year=2022, source_document_id="revision", unit="USD millions",
    )
    anchor = turn(1, "ACME FY2024 annual report. Save FY2022 consolidated gross profit as the baseline.")
    anchor.result = TurnResult(
        route="financial_tools", outcome="answered", disclosure_as_of=AS_OF,
        report_document_ids=["revision"], answer="irrelevant", comparison_definition=basis,
    )
    message = "Filing year consolidated gross profit minus the saved baseline, in USD billions"
    if case == "different_session":
        anchor.conversation_id = "unrelated"
    if case == "later_cutoff":
        anchor.result.disclosure_as_of = date(2026, 5, 15)
    if case == "different_metric":
        message = message.replace("gross profit", "revenue")
    if case == "unsupported_unit":
        message = message.replace("USD", "EUR")
    if case == "extra_request":
        message += " and discuss the drivers"
    if case == "reverse":
        message = "The saved baseline minus filing year gross profit"
    if case == "stale":
        anchor.result.report_document_ids = ["original"]
    if case == "uncommitted":
        anchor.result.error_code = "failed"
    work, _ = work_for(tmp_path, monkeypatch, message)
    work.turn.sequence = 5
    ctx = work.prepared.planning_context
    ctx.comparison = SavedComparison(basis=basis, confirmed_in_turn_id=anchor.id)
    ctx.comparison_status = "available"
    result = saved_column_delta(work.prepared, work.turn, work.catalog, lambda *_: [anchor])
    if case == "exact":
        assert result.task.operation == "difference" and result.task.metric == "gross_profit"
        assert [t.year for t in result.task.targets] == [2024, 2022]
        assert result.usd_billions and result.history_id == anchor.id
    else:
        assert result is None


def test_retry_cannot_expand_a_verified_period_after_invalid_group(tmp_path, monkeypatch):
    from finrag.agent.state import TurnResult

    prior = turn(1, "Show ACME FY2024 results.")
    prior.result = TurnResult(
        outcome="answered", route="financial_tools", disclosure_as_of=AS_OF, answer="No prior text",
        report_document_ids=["original"], resolved_intent={
            "question": prior.input.raw_message, "tickers": ["ACME"], "fact_years": [2024],
        },
    )
    question = "Did warranty costs change for that year?"
    invalid = proposal(question, anchor=prior.id)
    invalid["intent"].update(business_members=["Unrelated", "Invented"], business_scope="Wrong")
    repair = proposal(question, anchor=prior.id)
    repair.pop("execution")
    repair.pop("data")
    repair["intent"]["fact_years"] = [2022, 2023, 2024]
    repair["research"]["temporal_scope"].update(source="catalog_default", source_quote="")
    work, calls = work_for(tmp_path, monkeypatch, question, [prior], [invalid, repair])
    update, dispatch, event = workflow.propose_tasks(work, work.prepared.request)
    assert not dispatch and len(calls) == 2
    assert event["confirmed_scope"]["fact_years"] == [2024]
    assert event["recovery_rejection_code"] == "confirmed_scope_changed_during_repair"
    assert update["result"].error_code == "financial_plan_rejected"


@pytest.mark.parametrize("fault", ["none", "changed_document", "stale_snapshot", "unknown_source"])
def test_historical_source_snapshot_must_still_match_catalog(tmp_path, monkeypatch, fault):
    from finrag.agent.state import TurnResult
    from finrag.financial.delivery import verified_history_sources

    work, _ = work_for(tmp_path, monkeypatch, "Use the report again.")
    work.catalog.by_id["original"].sha256 = "a" * 64
    result = TurnResult(
        route="financial_tools", outcome="answered", disclosure_as_of=AS_OF,
        report_document_ids=["original"],
        presentation={
            "as_of": date(2025, 4, 1) if fault == "stale_snapshot" else AS_OF,
            "statements": ["operating cash flow"],
            "citations": {"E1": {
                "document_id": "unknown" if fault == "unknown_source" else "original",
                "document_hash": ("b" if fault == "changed_document" else "a") * 64,
                "publication_id": "ed", "chunk_id": "segment",
                "spans": [{"block_id": "line", "start": 0, "end": 8}],
            }},
        },
    )
    assert verified_history_sources(result, work.catalog, AS_OF) == (fault == "none")
