from finrag.answering.provision_scope import correct_release_scope

SOURCES = {
    "E1": (
        "Sales of previously reserved inventory and settlements of excess inventory "
        "purchase obligations resulted in a provision release of $2.5 billion."
    ),
    "E2": "The company reversed $400 million of previously recognized charges on B43.",
    "E3": "The company reversed $2.5 billion of previously recognized charges on A12.",
}


def test_aggregate_release_cannot_be_attributed_to_both_products():
    text = "A12 和 B43 两笔费用均有转回，相关转回25亿美元[E1]，B43冲回4亿美元[E2]。"
    revised, changes = correct_release_scope(text, SOURCES)
    assert "25亿美元[E1]为库存相关转回合计" in revised
    assert "两笔费用均有转回" not in revised
    assert "B43冲回4亿美元[E2]" in revised
    assert changes == [{"decision": "aggregate_release_scope_restored", "citations": ["E1"]}]


def test_separately_cited_product_release_and_unrelated_amount_are_preserved():
    assert correct_release_scope("A12冲回25亿美元[E1][E3]。", SOURCES)[1] == []
    assert correct_release_scope("A12转回3亿美元[E1]。", SOURCES)[1] == []


def test_unsupported_inclusion_after_aggregate_is_trimmed_without_changing_charge():
    text = "全年库存计提释放25亿美元[E1]。A12原计提50亿美元（含后续释放调整）。"
    revised, changes = correct_release_scope(text, SOURCES)
    assert "公司合计" in revised
    assert "A12原计提50亿美元。" in revised
    assert len(changes) == 2


def test_provision_guidance_is_scoped_to_the_current_request_and_objectives():
    from finrag.answering.generation import PROVISION_GUIDANCE, answer_messages

    inputs = {
        "original_question": "公司披露的主要经营风险是什么？",
        "reading_context": "",
        "confirmed_context": {},
        "as_of": "2026-01-20",
    }
    data = {
        "inputs": inputs,
        "plan": {"needs": [{"description": "Explain the most material operating risks"}]},
        "runtime_evidence": [{"text": SOURCES["E1"]}],
    }
    assert PROVISION_GUIDANCE not in answer_messages(data)[0]["content"]
    question = {**data, "inputs": {**inputs, "original_question": "这笔存货减记有多少转回？"}}
    assert PROVISION_GUIDANCE in answer_messages(question)[0]["content"]
    scoped = {**data, "plan": {"needs": [{"description": "Compare annual inventory write-downs"}]}}
    assert PROVISION_GUIDANCE in answer_messages(scoped)[0]["content"]
