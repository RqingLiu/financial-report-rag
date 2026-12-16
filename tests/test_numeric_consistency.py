import pytest

from finrag.answering.numeric_consistency import reconcile_numbers


@pytest.mark.parametrize("label", ["四拆一（four-for-one）", "4拆1 (4-for-1)"])
def test_forward_split_requires_local_and_source_ratios(label):
    text = f"拆股为{label}[E2]。"
    fixed, changes = reconcile_numbers(text, {"E2": "a four-for-one stock split"})
    assert "每1股拆为4股" in fixed and changes[0]["citations"] == ["E2"]
    assert reconcile_numbers(fixed, {"E2": "a four-for-one stock split"}) == (fixed, [])


@pytest.mark.parametrize("text,source", [
    ("二拆一（two-for-one）[E1]", "three-for-one stock split"),
    ("二拆一（two-for-one）[E1]", "two-for-one stock split and four-for-one stock split"),
    ("一拆二（two-for-one）[E1]", "two-for-one stock split"),
    ("不是二拆一（two-for-one）[E1]", "two-for-one stock split"),
    ("二拆一（two-for-one）", "two-for-one stock split"),
    ("二拆一（two-for-one）[E1]", "one-for-two reverse stock split"),
])
def test_ambiguous_or_correct_split_is_unchanged(text, source):
    assert reconcile_numbers(text, {"E1": source}) == (text, [])


def test_rounding_only_applies_to_exact_cited_equation_and_matching_headline():
    text = "增长 16.66%（约17%）。(14-12)/12 = 2/12 ≈ 16.66%[E1]"
    sources = {"E1": "Sales | $ | 14 | | $ | 12"}
    fixed, changes = reconcile_numbers(text, sources)
    assert fixed == text.replace("16.66", "16.67")
    assert changes[0]["kind"] == "growth_rounding"
    assert reconcile_numbers(text, {"E1": "Sales | 14\nProfit | 12"}) == (text, [])
    for invalid in [text.replace("2/12", "3/12"), text.replace("增长", "利率"), text.replace("16.66", "16.45")]:
        assert reconcile_numbers(invalid, sources) == (invalid, [])


def test_conflicting_mean_does_not_silently_rewrite_an_answer():
    from finrag.answering.numeric_consistency import conflicting_mean

    assert conflicting_mean("算术平均值为 5.7%。两者算术平均=(2%+6%)/2≈4%。")
    assert conflicting_mean("算术平均值为 4%。算术平均=(2%+6%)/3≈4%。")
    assert not conflicting_mean("算术平均值约为 4%。算术平均=(2.2%+6%)/2≈4.1%。")
    assert not conflicting_mean("两家算术平均值为 3% 和 5%。")
