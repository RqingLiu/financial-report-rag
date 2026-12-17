"""Exercise the opt-in compiler with synthetic facts independent of the development receipts."""

import json

import pytest

from finrag.agent.planner import PlanRejected
from finrag.financial.staged import selected_period_proof
from finrag.financial.synthesis import Delivery
from finrag.financial.workflow import ResearchProof

TABLE = "Net margin | 8.3 | % | 12.0 | %"
DRIVER = "Renewals increased only in the wholesale channel."
ANCHOR = "The unfavorable impact from rebates was 1.5% in fiscal year 2031"
CONTEXT = ANCHOR + " and 1.2% in fiscal year 2030."
PAIR = "ELM FY2031 net margin was 8.30%, below FY2030 net margin 12.00%"
CAUSE = "ELM FY2031 续费仅在批发渠道增长"
OFFSET = "ELM FY2031 返利产生了1.5%的不利影响"


def delivery(line=CONTEXT):
    def rate(year, value):
        return {"metric": "net_margin", "name": "合并净利率", "unit": "%", "value": value,
                "reduction": None, "operands": [{"ticker": "ELM", "fact_fy": year}]}

    return Delivery(json.dumps({
        "need": {"id": "why"}, "selected_year": 2031, "scope": [{"ticker": "ELM"}],
        "data": {"V1": rate(2030, "12.04"), "V2": rate(2031, "8.31")},
        "evidence": [{"citation": "E1", "text": TABLE}, {"citation": "E2", "text": DRIVER},
                     {"citation": "E3", "text": line}],
    }))


def reply(*claims, gaps=()):
    return {"finish_reason": "stop", "answer": json.dumps({
        "claims": [{"text": text, "sources": [{"id": key, "quote": quote}]} for text, key, quote in claims],
        "missing_evidence": gaps,
    })}


def test_redundant_comparison_only_and_literal_source_preserve_scope():
    raw = reply((PAIR, "E1", TABLE), (CAUSE, "E2", DRIVER), (OFFSET, "E3", ANCHOR))
    with pytest.raises(PlanRejected, match="claim_period_mismatch"):
        delivery().parse(raw)  # Strict path is unchanged.
    audit = []
    draft = delivery().parse_evidence(raw, audit)
    assert [v["action"] for v in audit] == ["covered_by_data", "validated", "verbatim_source"]
    projected, removed = selected_period_proof(ResearchProof(draft, []), 2031)
    assert removed == 0
    section, = projected.draft["structured_answer"]["sections"]
    assert section["answer"] == f"{CAUSE}[E2]。\n“{CONTEXT}”[E3]。"
    assert projected.draft["claim_bindings"][1]["sources"] == {"E3": [CONTEXT]}


@pytest.mark.parametrize("bad", [
    PAIR + " only for renewals", PAIR + "，不含税费", PAIR + "，主因是价格", PAIR.replace("below", "above"),
    PAIR.replace("8.30%", "8.31%"), PAIR.replace("12.00%", "12个百分点"), PAIR.replace("2030", "2029"),
    PAIR.replace("ELM", "ASH"), PAIR.replace("net margin", "gross margin"),
])
def test_never_delete_possible_qualification_or_conflicting_comparison(bad):
    audit = []
    with pytest.raises(PlanRejected, match="claim_period_mismatch"):
        delivery().parse_evidence(reply((bad, "E1", TABLE), (CAUSE, "E2", DRIVER)), audit)
    assert [a["action"] for a in audit] == ["reject", "validated"]


def test_duplicate_alone_cannot_satisfy_an_explanation_or_erase_a_gap():
    pair = ("ELM 2030财年的合并净利率为12%，高于2031财年的8.3%", "E1", TABLE)
    with pytest.raises(PlanRejected, match="claim_explanation_missing"):
        delivery().parse_evidence(reply(pair), [])
    draft = delivery().parse_evidence(reply(pair, (CAUSE, "E2", DRIVER), gaps=["抵消项"]), [])
    section, = draft["structured_answer"]["sections"]
    assert section["missing_evidence"] == ["抵消项"] and section["status"] == "partial"


@pytest.mark.parametrize("line", [
    CONTEXT.replace("2030", "2027"), CONTEXT + " " + CONTEXT, "Not " + CONTEXT,
    ANCHOR + " and 14% for another segment.", ANCHOR + " in a forecast for 2035.",
    ANCHOR + " and 0.5% in fiscal year 2029.", ANCHOR + " with incomplete context",
])
def test_source_recovery_refuses_unbound_or_ambiguous_continuations(line):
    draft = delivery(line).parse_evidence(reply((OFFSET, "E3", ANCHOR)), [])
    assert "source_period" not in draft["claim_bindings"][0]


def test_invalid_anchor_or_injected_source_period_never_reaches_the_answer():
    with pytest.raises(PlanRejected, match="claim_excerpt_not_in_cited_source"):
        delivery().parse_evidence(reply((PAIR, "E1", DRIVER), (CAUSE, "E2", DRIVER)), [])
    raw = reply((CAUSE, "E2", DRIVER))
    data = json.loads(raw["answer"])
    data["claims"][0]["source_period"] = 2031
    with pytest.raises(PlanRejected, match="claim_schema_invalid"):
        delivery().parse_evidence({**raw, "answer": json.dumps(data)}, [])


@pytest.mark.parametrize("text", [
    OFFSET + "，仅限部分地区", OFFSET.replace("1.5%", "1.6%"), OFFSET.replace("1.5%", "1.5个百分点"),
])
def test_do_not_substitute_a_quote_for_a_compound_or_different_measure(text):
    draft = delivery().parse_evidence(reply((text, "E3", ANCHOR)), [])
    assert "source_period" not in draft["claim_bindings"][0]
    assert draft["claim_bindings"][0]["text"] == text
