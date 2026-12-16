import pytest

from finrag.answering.money_scale import recover_money_scale


@pytest.mark.parametrize("field", ["limitations", "missing_evidence"])
def test_note_scale_requires_the_same_citation_as_body(field):
    from finrag.answering.generation import check_auxiliary_scales

    notes = ["未计入 7.5 亿美元（$7.5 billion）[E4]。", "另有 7.5 亿美元未核实。"]
    edits = check_auxiliary_scales(notes, {"E4": "Accrual of $ 7.5 billion."}, field)
    assert notes == ["未计入 75 亿美元（$7.5 billion）[E4]。", "另有 7.5 亿美元未核实。"]
    assert len(edits) == 1 and edits[0]["field"] == field and edits[0]["index"] == 0


def test_repairs_cited_monetary_scales_without_rewriting_original_receipt():
    answer = "甲的收入为35.25亿美元[E1]，乙为6.4亿美元[E2]。"
    fixed, audit = recover_money_scale(answer, {"E1": "Net revenue was $35.25 billion.",
                                               "E2": "Net revenue was USD 6.4 billion."})
    assert fixed == "甲的收入为352.5亿美元[E1]，乙为64亿美元[E2]。"
    assert [row["citations"] for row in audit] == [["E1"], ["E2"]]


def test_repairs_a_compared_value_with_a_shared_sentence_citation():
    text = "本期现金资本支出128.3亿美元（上年为777亿美元）[E6]。"
    fixed, audit = recover_money_scale(text, {"E6": "Cash capex was $77.7 billion and $128.3 billion."})
    assert fixed == "本期现金资本支出1,283亿美元（上年为777亿美元）[E6]。"
    assert len(audit) == 1


@pytest.mark.parametrize("claim,evidence", [
    ("5亿美元[E1]", "Expenses were $500 million and revenue was $5 billion."),
    ("5亿美元[E1]", "The amount was C$5 billion."),
    ("5亿美元[E1]", "The amount was $5 million or $5 billion."),
    ("5亿美元。此处无引用。", "The amount was $5 billion."),
    ("4.9亿美元[E1]", "The amount was $5 billion."),
])
def test_does_not_guess_when_conversions_are_supported_or_ambiguous(claim, evidence):
    assert recover_money_scale(claim, {"E1": evidence}) == (claim, [])
