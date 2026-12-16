"""Independent fixtures for the writer and the final explanation filter."""
import json
from types import SimpleNamespace

import pytest

from finrag.agent.planner import PlanRejected
from finrag.answering.generation import generate_answer
from finrag.financial.explanation import ExplanationHandoff, review_explanation
from finrag.serving.config import ServingConfig

GAIN = "Renewals rose as more customers moved to annual contracts."
DRAG = "Longer installation times offset part of the increase."
FIRST = {"text": "更多客户改签年约，推动续约增长", "sources": [{"id": "E1", "quote": "moved to annual contracts"}]}
SECOND = {"text": "安装时间延长抵消了部分增长", "sources": [{"id": "E2", "quote": "Longer installation times"}]}


def inputs():
    return {
        "inputs": {"original_question": "续约增长的原因和抵消因素？", "as_of": "2031-04-10",
                   "reading_context": "", "confirmed_context": {}},
        "plan": {"needs": [{"id": "why", "description": "renewal drivers", "source_quote": "续约增长"}],
                 "companies": [{"ticker": "PINE", "report_years": [2030]}]},
        "runtime_evidence": [
            {"citation": key, "document_id": "pine-annual", "ticker": "PINE", "fiscal_year": 2030,
                 "filed_at": "2031-04-10", "text": body}
            for key, body in (("E1", GAIN), ("E2", DRAG))
        ],
    }


class Fixed:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.calls = []

    def generate(self, messages, *, purpose, **kwargs):
        self.calls.append(purpose)
        return {"answer": json.dumps(next(self.replies)), "finish_reason": "stop"}


def draft(*claims, gaps=()):
    return {"claims": list(claims), "missing_evidence": list(gaps)}


def write(data, model):
    return generate_answer(data, model, claim_document="pine-annual", hide_single_heading=True)


def join(data, result):
    need = SimpleNamespace(id="why", source_quote="续约增长")
    plan = SimpleNamespace(needs=[need], as_of="2031-04-10")
    handoff = ExplanationHandoff(plan, {"why": frozenset({"pine-annual"})}, {"why": ()}, recover_disclosure=True)
    return review_explanation(handoff, result, data["runtime_evidence"], allow_comparison=False)


@pytest.mark.parametrize("shared", [True, False])
def test_distinct_claims_survive_join_with_their_own_sources(shared):
    data = inputs()
    if shared:
        data["runtime_evidence"][0]["text"] += " " + DRAG
    ref = "E1" if shared else "E2"
    other = dict(SECOND, sources=[dict(SECOND["sources"][0], id=ref)])
    model = Fixed(draft(FIRST, other))
    result = write(data, model)
    answers, missing, statements, _ = join(data, result)
    assert len(statements) == 2 and not missing and model.calls == ["planned_answer"]
    assert FIRST["text"] + "[E1]" in answers["why"] and SECOND["text"] + f"[{ref}]" in answers["why"]
    assert len(result["claim_bindings"]) == 2 and GAIN not in result["answer"]


@pytest.mark.parametrize("change", [
    {"id": "E9"}, {"id": "E2"}, {"quote": "moved to monthly contracts"}, {"quote": " "},
])
def test_unbound_or_invented_source_needs_new_claim(change):
    invalid = dict(FIRST, sources=[{**FIRST["sources"][0], **change}])
    bad = draft(invalid, SECOND)
    model = Fixed(bad, bad)
    with pytest.raises(PlanRejected):
        write(inputs(), model)
    assert model.calls == ["planned_answer", "answer_contract_repair"]


@pytest.mark.parametrize("text", [
    "原因甲；抵消项乙", "原因甲; 抵消项乙", "First cause. Another cause", "原因甲。抵消项乙",
    "一项结论[E2]", "原因甲\n抵消项乙", "  ",
])
def test_no_citation_transfer_or_silent_loss(text):
    model = Fixed(draft(dict(FIRST, text=text)), draft(FIRST, SECOND))
    result = write(inputs(), model)
    assert model.calls == ["planned_answer", "answer_contract_repair"]
    assert len(join(inputs(), result)[2]) == 2


@pytest.mark.parametrize("change", [
    {"document_id": "old"}, {"ticker": "FIR"}, {"fiscal_year": 2029},
    {"filed_at": "2031-04-11"}, {"filed_at": "bad-date"}, {"citation": "E2"},
])
def test_reject_conflicting_evidence_before_sending(change):
    data = inputs()
    data["runtime_evidence"][0].update(change)
    model = Fixed(draft(FIRST, SECOND))
    with pytest.raises(PlanRejected):
        write(data, model)
    assert model.calls == []


def test_gaps_are_separate_from_supported_claims():
    model = Fixed(draft(FIRST, gaps=["抵消因素"]))
    result = write(inputs(), model)
    assert result["structured_answer"]["sections"][0]["status"] == "partial"
    assert result["answer"].count("抵消因素") == 1
    assert join(inputs(), result)[1] == ["why"]


def test_filter_cannot_mark_an_incomplete_claim_set_complete():
    data = inputs()
    result = write(data, Fixed(draft(FIRST, SECOND)))
    data["runtime_evidence"][1]["document_id"] = "other"
    answers, missing, _, audit = join(data, result)
    assert missing == ["why"] and "抵消" not in answers.get("why", "")
    assert audit["required_explanation_gaps"]["why"] == "claim_not_delivered"


def test_default_keeps_legacy_contract():
    assert ServingConfig().claim_delivery is False
    model = Fixed({"sections": [{"need_id": "why", "answer": "续约增加[E1]。",
                                 "status": "supported", "missing_evidence": []}], "limitations": []})
    assert "claim_bindings" not in generate_answer(inputs(), model)


def test_repair_stops_at_control_budget():
    from finrag.agent.policy import PolicyStop, RunControl, RunPolicy, bind_control

    model = Fixed(draft(dict(FIRST, sources=[])), draft(FIRST))
    control = RunControl("probe", RunPolicy(max_schema_repairs=0))
    with bind_control(control), pytest.raises(PolicyStop, match="schema_repair_budget_exhausted"):
        write(inputs(), model)
    assert model.calls == ["planned_answer"]


def test_missing_claims_cannot_masquerade_as_supported():
    result = write(inputs(), Fixed(draft(gaps=["所问指标的年度变动说明"])))
    assert result["structured_answer"]["sections"][0]["status"] == "missing"
    assert not result["claim_bindings"]


def test_anchor_cannot_cross_sources_and_multiple_sources_keep_their_own_excerpts():
    invalid = dict(FIRST, sources=[{"id": "E1", "quote": GAIN + " " + DRAG}])
    valid = {"text": "安装延期抵消了部分续约增幅", "sources": FIRST["sources"] + SECOND["sources"]}
    result = write(inputs(), Fixed(draft(invalid), draft(valid)))
    assert result["attempts"][0]["validation_error"] == "claim_excerpt_not_in_cited_source"
    assert "[E1][E2]" in result["answer"]


def test_malformed_sources_do_not_expand_the_output_contract():
    forged = dict(draft(FIRST), need_id="other", status="supported", ticker="FIR")
    with pytest.raises(PlanRejected, match="claim_schema_invalid"):
        write(inputs(), Fixed(forged, forged))


def test_filing_check_requires_publication_url_and_date():
    from finrag.financial.delivery import matches_filing

    filing = SimpleNamespace(id="A", ticker="TEST", fiscal_year=2030, filed_at="2031-01-08",
                             source_url="https://example.org/filing")
    catalog = SimpleNamespace(by_id={"A": filing})
    row = {"document_id": "A", "ticker": "TEST", "fiscal_year": 2030, "filed_at": filing.filed_at, "source_url": filing.source_url}
    assert matches_filing("A", [row], catalog, filing.filed_at)
    assert not matches_filing("A", [dict(row, source_url="https://example.org/other")], catalog, filing.filed_at)
    assert not matches_filing("A", [dict(row, filed_at="2031-01-01")], catalog, filing.filed_at)
    assert not matches_filing("A", [row], catalog, "2031-01-07")


def test_equal_sentence_count_cannot_mask_a_replaced_claim():
    data = inputs()
    result = write(data, Fixed(draft(FIRST, SECOND)))
    part = result["structured_answer"]["sections"][0]
    part["answer"] = part["answer"].replace(SECOND["text"] + "[E2]", FIRST["text"] + "[E1]")
    _, missing, statements, audit = join(data, result)
    assert len(statements) == 2
    assert missing == ["why"]
    assert audit["required_explanation_gaps"]["why"] == "claim_not_delivered"
