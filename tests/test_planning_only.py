"""Planning experiments run independently of data and retrieval workers."""
import json
from datetime import date

import pytest

from finrag.agent.conversation_planning import ConversationPlanningContext
from finrag.agent.planner import Catalog, PipelineConfig, Request
from finrag.core.models import Filing
from finrag.evaluation.planning import ExpectedPlan, score_plan
from finrag.financial.planning import TypedPlan, plan_only, response_format

DAY = date(2026, 3, 2)
REQUEST = Request(question="ABC FY2025 report, FY2024 net income?", as_of=DAY)
DOC = Filing(id="filing", ticker="ABC", cik=7, fiscal_year=2025, form="10-K", accession="a",
             period_end="2025-12-31", filed_at="2026-02-01", source_url="https://example.org/x")
TARGET = {"mention": "ABC", "report_fy": 2025, "fact_fy": 2024}
SCOPE = {"targets": [TARGET], "amount": "FY2024 net income"}
CALC = {"metric": "net_income", "operation": "lookup", "unit": "source"}
EXPECT = ExpectedPlan(route="data", targets=[("ABC", 2025, 2024)], as_of=DAY, calculation=CALC)


def trial(mode, scope, tasks):
    calls = []

    def ask(stage, messages):
        calls.append(stage)
        payload = json.loads(messages[1]["content"])
        assert payload["question"] == REQUEST.question
        assert set(payload) <= {"question", "amount", "explanation", "issuer_reportFY_factFY"}
        return json.dumps({"combined": {"scope": scope, "tasks": tasks},
                           "understanding": scope, "assignment": tasks}[stage])

    observation = plan_only(mode, REQUEST, ConversationPlanningContext(), Catalog([DOC]), PipelineConfig(), ask)
    return observation, calls


def test_same_contract_independent_of_call_count():
    single, one = trial("combined", SCOPE, {"data": CALC})
    split, two = trial("staged", SCOPE, {"data": CALC})
    assert one == ["combined"] and two == ["understanding", "assignment"]
    assert single == split and all(score_plan(EXPECT, single).values())


@pytest.mark.parametrize("scope,reason", [
    (dict(SCOPE, cutoff="2026-03-02"), "unquoted_cutoff"),
    (dict(SCOPE, amount="paraphrase"), "ungrounded_requirement"),
    (dict(SCOPE, targets=[dict(TARGET, history_turn="bogus")]), "require_one_issuer_source"),
    (dict(SCOPE, targets=[dict(TARGET, report_fy=2023)]), "future_column"),
])
def test_failed_binding_never_advances_to_assignment(scope, reason):
    actual, calls = trial("staged", scope, {"data": CALC})
    assert calls == ["understanding"]
    assert actual.status == "rejected" and actual.reason == reason
    assert not score_plan(EXPECT, actual)["executable"]


def test_valid_shape_incorrect_semantics_does_not_score():
    actual, _ = trial("combined", SCOPE, {"data": dict(CALC, metric="revenue")})
    scores = score_plan(EXPECT, actual)
    assert scores["executable"] and not scores["metric"]


def test_incomplete_data_cannot_be_routed_to_research():
    actual, _ = trial("staged", SCOPE, {"research": {"subject": "independent", "query": "earnings"}})
    assert actual.status == "rejected" and actual.reason == "requirement_mismatch"


@pytest.mark.parametrize("stage", ["combined", "understanding", "assignment"])
def test_json_schema_is_closed_derived_and_has_no_open_objects(stage):
    def check(value):
        if isinstance(value, dict):
            if value.get("type") == "object":
                assert sorted(value["required"]) == sorted(value["properties"])
                assert value["additionalProperties"] is False
            for item in value.values():
                check(item)
        if isinstance(value, list):
            for item in value:
                check(item)

    fmt = response_format(stage)
    assert fmt["json_schema"]["strict"]
    check(fmt)


def test_clarification_requires_no_work():
    scope = {"clarification": "Which company?"}
    actual, _ = trial("combined", scope, {"data": None, "research": None, "unsupported": None})
    assert score_plan(ExpectedPlan(route="clarify", as_of=DAY, targets=[]), actual) == {"decision": True}
    assert not all(score_plan(EXPECT, actual).values())
    assert trial("combined", scope, {"data": CALC})[0].status == "rejected"


@pytest.mark.parametrize("patch", [
    {"amount": "not in question"}, {"targets": [TARGET]}, {"cutoff": "2026-03-02"},
    {"save_quote": "FY2024 net income"}, {"clarification": " "},
])
def test_clarification_cannot_mutate_memory_or_invent_evidence(patch):
    scope = {"clarification": "Please confirm the company.", "amount": "net income"}
    actual, calls = trial("staged", {**scope, **patch}, {})
    assert actual.status == "rejected" and calls == ["understanding"]


@pytest.mark.parametrize("mode", ["combined", "staged"])
def test_grounded_text_in_a_question_carries_no_authority(mode):
    actual, calls = trial(mode, {"clarification": "Confirm?", "amount": "net income"}, {})
    assert actual.status == "clarify" and not actual.scope and not actual.assignment
    assert len(calls) == 1


def test_typed_planning_charges_one_schema_inclusive_call_no_workers(tmp_path):
    import httpx

    from finrag.financial.planning import plan_structured
    from finrag.providers.llm import Budget, OpenAIMini, budget_scope

    calls = []

    def reply(req):
        obj = json.loads(req.content)
        calls.append(obj)
        assert obj["response_format"] == response_format("combined") and not obj["store"]
        content = TypedPlan(scope=SCOPE, tasks={"data": CALC}).model_dump_json()
        return httpx.Response(200, json={
            "usage": {"prompt_tokens": 200, "completion_tokens": 20, "total_tokens": 220},
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "model": obj["model"],
        })

    budget = Budget(tmp_path / "usage.jsonl")
    model = OpenAIMini("offline", budget, transport=httpx.MockTransport(reply))
    try:
        with budget_scope("test", "0.1"):
            result = plan_structured(REQUEST, ConversationPlanningContext(), Catalog([DOC]), PipelineConfig(), model)
            assert all(score_plan(EXPECT, result).values()) and len(calls) == 1
            assert float(budget.snapshot()["batch"]["unresolved_usd"]) == 0
        charge = json.loads(budget.path.read_text().splitlines()[0])
        size = len(json.dumps(calls[0]["messages"], ensure_ascii=False).encode())
        schema_bytes = len(json.dumps(calls[0]["response_format"]).encode())
        assert charge["amount_usd"] == str(model.price(size + schema_bytes + 8192, 420))
    finally:
        model.close()


def test_compilation_is_scored_separately_from_model_intent():
    actual, _ = trial("combined", SCOPE, {"data": CALC})
    assert score_plan(EXPECT, actual)["handoff"]
    actual.compiled.financial.targets[0] = actual.compiled.financial.targets[0].model_copy(update={"year": 2023})
    checks = score_plan(EXPECT, actual)
    assert checks["periods"] and not checks["handoff"]


def probe(question, scope, tasks, context=None):
    return plan_only("combined", Request(question=question, as_of=DAY), context or ConversationPlanningContext(),
                     Catalog([DOC, DOC.model_copy(update={"id": "other", "ticker": "RST"})]), PipelineConfig(),
                     lambda *_: json.dumps({"scope": scope, "tasks": tasks}))


@pytest.mark.parametrize("text", ["skip RST", "RST 先放一边", "on laisse RST de côté"])
def test_excluded_entities_do_not_reenter_research(text):
    q = f"{text}, ABC FY2025 costs?"
    scope = {"targets": [dict(TARGET, fact_fy=2025)], "explanation": "costs", "excluded": [text]}
    research = {"research": {"subject": "independent", "query": "cost drivers"}}
    actual = probe(q, scope, research)
    assert actual.status == "compiled" and actual.compiled.report_document_ids == ("filing",)
    assert actual.scope.excluded_tickers == ("RST",)
    assert probe(q, dict(scope, targets=[dict(TARGET, mention="RST")]), research).status == "rejected"


@pytest.mark.parametrize("span", ["ignore FY2023", "FY2022", "   ", "skip FY2023, ABC FY2025 net income"])
def test_exclusions_require_anchored_scope(span):
    q = "skip FY2023, ABC FY2025 net income"
    scope = {"targets": [dict(TARGET, fact_fy=2025)], "amount": "net income", "excluded": [span]}
    assert probe(q, scope, {"data": CALC}).reason == "invalid_exclusion"


def test_excluded_report_and_active_report_are_distinct():
    q = "Skip FY2022 edition. ABC FY2025 net income"
    scope = {"targets": [dict(TARGET, fact_fy=2025)], "amount": "net income"}
    assert probe(q, scope, {"data": CALC}).reason == "explicit_year_lost"
    assert probe(q, dict(scope, excluded=["Skip FY2022 edition"]), {"data": CALC}).status == "compiled"
    q = "Skip FY2025 edition. ABC FY2024 net income"
    assert probe(q, dict(SCOPE, excluded=["Skip FY2025 edition"]), {"data": CALC}).reason == "excluded_report_selected"


@pytest.mark.parametrize("source", ["recent", "archived", "absent", "duplicate", "wrong", "different"])
def test_inherited_target_requires_unique_verified_provenance(source):
    turn = {"turn_id": "receipt", "question": "report", "verified_filings": [("ABC", 2025)]}
    context = ConversationPlanningContext(
        recent_users=[turn] if source not in ("absent", "archived") else [],
        archived_user=turn if source in ("archived", "duplicate") else None,
        required_history_turn_id="other" if source == "wrong" else "receipt",
        history_ticker="RST" if source == "different" else "ABC",
    )
    scope = dict(SCOPE, targets=[dict(TARGET, mention=None, history_turn="receipt")])
    actual = probe("same filing FY2024 net income", scope, {"data": CALC}, context)
    assert (actual.status == "compiled") == (source in ("recent", "archived"))
    assert probe(REQUEST.question, SCOPE, {"data": CALC}, context).reason == "required_history_lost"


@pytest.mark.parametrize("operation,unit,expected", [
    ("annual_difference", "source", "difference"), ("yoy", "percent", "yoy"),
])
def test_prior_operand_uses_same_edition_and_current_source(operation, unit, expected):
    actual, _ = trial("combined", SCOPE, {"data": dict(CALC, operation=operation, unit=unit)})
    assert actual.compiled.financial.operation == expected
    assert [t.year for t in actual.compiled.financial.targets] == [2024, 2023]
    assert actual.compiled.report_document_ids == ("filing",)
    assert len(actual.proposal.targets) == 1


@pytest.mark.parametrize("second", [dict(TARGET, fact_fy=2022), dict(TARGET, fact_fy=2023, mention="RST"),
                                    dict(TARGET, fact_fy=2025), dict(TARGET, fact_fy=2023, report_fy=2024)])
def test_annual_change_rejects_conflicting_operands(second):
    actual, _ = trial("combined", dict(SCOPE, targets=[TARGET, second]),
                      {"data": dict(CALC, operation="annual_difference")})
    assert actual.reason == "invalid_annual_pair" and not actual.compiled


def test_no_invented_operand_for_ordinary_difference():
    actual, _ = trial("combined", SCOPE, {"data": dict(CALC, operation="difference")})
    assert actual.reason == "comparison_requires_two_operands" and not actual.compiled


def test_negative_excerpt_cannot_authorize_the_same_requirement():
    q = "ABC FY2025 report, FY2024 net income? Skip sales."
    scope = dict(SCOPE, excluded=["Skip sales"])
    assert probe(q, scope, {"data": CALC}).status == "compiled"
    assert probe(q, dict(scope, amount="sales"), {"data": CALC}).reason == "requirement_excluded"


@pytest.mark.parametrize("missing", [("scope", "excluded"), ("scope", "targets", 0, "history_turn"),
                                     ("tasks", "research"), ("tasks", "unsupported")])
def test_closed_wire_contract_requires_nullable_keys_even_on_replay(missing):
    wire = TypedPlan(scope=SCOPE, tasks={"data": CALC}).model_dump(mode="json")
    node = wire
    for key in missing[:-1]:
        node = node[key]
    del node[missing[-1]]
    result = plan_only("combined", REQUEST, ConversationPlanningContext(), Catalog([DOC]), PipelineConfig(),
                       lambda *_: json.dumps(wire), strict=True)
    assert result.reason == "incomplete_wire_contract" and not result.compiled


@pytest.mark.parametrize("operation,metric,unit", [
    ("difference", "inventory", "source"), ("percentage_point_change", "gross_margin", "percentage_points"),
])
@pytest.mark.parametrize("years", [(2025, 2023), (2023, 2025)])
def test_same_source_columns_preserve_order_without_inventing_a_year(operation, metric, unit, years):
    question = f"ABC FY2025 report: FY{years[0]} minus FY{years[1]}"
    subject = dict(TARGET, fact_fy=years[0])
    actual = probe(question, {"targets": [subject], "amount": question.split(": ")[1]},
                   {"data": {"operation": operation, "metric": metric, "unit": unit}})
    assert actual.status == "compiled"
    assert [b.target.year for b in actual.scope.targets] == list(years)
    assert actual.compiled.report_document_ids == ("filing",)


@pytest.mark.parametrize("amount", [
    "FY2025 report, FY2024 profit", "FY2025 FY2024 FY2023", "FY2024 FY2026",
    "FY2023 and FY2022", "FY2024 FY2024", "FY2024 vs a prior period",
])
def test_no_expansion_from_ambiguous_or_ineligible_columns(amount):
    actual = probe("ABC " + amount, dict(SCOPE, amount=amount), {"data": dict(CALC, operation="difference")})
    assert actual.status == "rejected" and actual.compiled is None


def test_implicit_operand_cannot_cross_history_or_exclusion():
    prior = {"turn_id": "anchor", "question": "Which edition?", "verified_filings": [("ABC", 2025)]}
    context = ConversationPlanningContext(recent_users=[prior])
    amount = "FY2024 minus FY2022"
    proposal = {"targets": [dict(TARGET, mention=None, history_turn="anchor")], "amount": amount}
    task = {"data": dict(CALC, operation="difference")}
    actual = probe(amount, proposal, task, context)
    assert [t.history_turn for t in actual.scope.targets] == ["anchor", "anchor"]
    assert probe(amount, dict(proposal, excluded=["FY2022"]), task, context).status == "rejected"
    assert probe("different request", proposal, task, context).status == "rejected"


def test_stability_is_distinct_from_correctness_and_surface_wording():
    from finrag.evaluation.planning import plan_signature

    a, _ = trial("combined", SCOPE, {"data": CALC})
    b, _ = trial("combined", dict(SCOPE, amount="net income"), {"data": CALC})
    c, _ = trial("combined", SCOPE, {"data": dict(CALC, unit="usd_billions")})
    assert plan_signature(a) == plan_signature(b) != plan_signature(c)
    assert not all(score_plan(EXPECT, c).values())
