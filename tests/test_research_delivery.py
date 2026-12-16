"""Issuer, unit, and citation invariants in delivery of saved Research answers."""

import json
import re

import pytest

from finrag.answering.generation import generate_answer


def run_writer(bodies, limits=(), *, shared=False, gap=None, research=True, question="比较变化。",
               inherited=False, issuers=("AAA", "BBB"), default=False):
    sources = [
        {"ticker": name, "document_id": name + "_annual", "citation": f"E{i + 1}",
         "period_end": f"2021-0{i + 1}-28", "fiscal_year": 2021}
        for i, name in enumerate(issuers)
    ]
    sections, needs = [], []
    for i, body in enumerate(bodies):
        key = f"item{i}"
        needs.append({"id": key, "description": "比较变化"})
        sections.append({
            **({"need_ids": [key]} if shared else {"need_id": key}),
            "answer": body, "status": "partial" if gap else "supported",
            "citations": re.findall(r"\[(E\d+)\]", body), "missing_evidence": [gap] if gap else [],
        })
    raw = json.dumps({"sections": sections, "limitations": limits}, ensure_ascii=False)
    plan = {"needs": needs, "companies": [{"ticker": ticker, "report_years": [2021]} for ticker in issuers],
            "temporal_scope": {"source": "catalog_default" if default else "user_question"}, "as_of": "2024-01-01"}
    data = {"plan": plan, "runtime_evidence": sources, "inputs": {
        "original_question": question, "reading_context": "", "confirmed_context": {}, "as_of": plan["as_of"],
    }}
    if inherited:
        data["conversation_resolution"] = {"intent": {
            "history_source_turn_ids": ["prior"], "tickers": ["AAA"], "fact_years": [2021],
        }}

    class Writer:
        def generate(self, messages, **kwargs):
            return {"answer": raw, "finish_reason": "stop"}

    result = generate_answer(data, Writer(), research_view=research, writer_plan=plan if shared else None)
    assert len(result["attempts"]) == 1
    assert result["raw_json_answer"] == raw == result["attempts"][0]["response"]["answer"]
    return result


@pytest.mark.parametrize("shared", [False, True])
def test_separate_scopes_keep_cited_facts_and_comparison(shared):
    core = "AAA 涉及部分厂房和机器[E1]；BBB 涉及厂房及某些机器[E2]。方向相反"
    result = run_writer([core + "，且均只涉及厂房和机器中的一部分。"], shared=shared)
    assert result["answer"] == core + "。"
    assert result["structured_answer"]["sections"][0]["answer"] == result["answer"]
    assert result["presentation_audit"]["edits"] == [{"decision": "issuer_qualifiers", "needs": ["item0"]}]


@pytest.mark.parametrize("text", [
    "AAA 涉及部分厂房和机器[E1]；BBB 涉及某些厂房和机器[E2]。两者均涉及部分厂房和机器。",
    "AAA 涉及部分厂房和机器[E1]；BBB 涉及厂房及某些机器[E1]。两者均涉及部分厂房和机器。",
    "AAA 涉及部分厂房和机器[E1]；BBB 涉及厂房及某些机器[E2]。两者均涉及部分厂房和机器[E2]。",
    "AAA 涉及部分厂房和机器[E1]；BBB 涉及厂房及某些机器[E2]。两者均涉及部分厂房和仓库。",
    "AAA 涉及部分厂房和机器[E1]；BBB 涉及厂房及某些机器[E2]。两者均涉及部分厂房和机器，金额不明。",
])
def test_ambiguous_or_material_qualifications_stay(text):
    assert run_writer([text])["answer"] == text


def test_preserve_individual_scales_source_cutoff_and_explicit_calculation_limit():
    text = "FY2021 为 1.2 亿美元[E1]，上年为 8 千万美元[E1]。"
    note = "按合并报表，金额单位为百万美元，除文中标注的十亿美元外。"
    limits = [note, "差额未经工具核验。"]
    result = run_writer([text], limits, default=True)
    assert text in result["answer"]
    assert "信息截至 2024-01-01" in result["answer"]
    assert result["structured_answer"]["limitations"][1:] == ["按合并报表。", limits[-1]]
    assert note in run_writer([text], limits, research=False)["answer"]


@pytest.mark.parametrize(("body", "note"), [
    ("变动为 6 亿美元，比较值 500[E1]。", "金额单位为百万美元。"),
    ("变动为 6 亿美元[E1]。\n|本期|上期|\n|5|4|", "金额单位为百万美元。"),
    ("本期 6 亿美元，上年 8 亿欧元[E1]。", "金额单位为百万美元。"),
    ("本期 6 亿美元[E1]。", "原表列报，金额单位为百万美元。"),
    ("本期 6 亿美元[E1]。", "金额单位为百万美元，按期末汇率折算。"),
    ("本期 6 亿美元[E1]。", "未核实总额 600；金额单位为百万美元。"),
])
def test_keep_unit_notes_with_other_meanings_or_bare_amounts(body, note):
    assert note in run_writer([body], [note])["answer"]


def test_do_not_suppress_requested_units_or_partial_answer_limits():
    body, note = "变动为 2 亿美元[E1]。", "金额单位为百万美元。"
    assert note in run_writer([body], [note], question="原表金额单位是什么？")["answer"]
    result = run_writer([body], [note], gap="合并范围未核实")
    assert note in result["answer"] and "合并范围未核实" in result["answer"]
    assert "edits" not in result["presentation_audit"]


def test_repeat_requires_same_issuer_date_and_previously_visible_citations():
    before = ["AAA 期末 2021-01-28[E1]。", "BBB 期末 2021-02-28[E2]。"]
    suffix = "期末日不同：AAA 为 2021-01-28[E1]，BBB 为 2021-02-28[E2]，未调整。"
    compared = "两者不可直接比较[E1][E2]。"
    result = run_writer([*before, compared + suffix])
    assert result["answer"].endswith(compared + "期末日不同，未调整。")
    for original in (suffix, compared + suffix.replace("01-28", "01-30"), compared + suffix.replace("BBB 为", "AAA 为")):
        assert run_writer([*before, original])["answer"].endswith(original)


def test_unique_history_binding_and_exclusions_only():
    note = "“这份报告”未提供文档 ID，按 AAA FY2021 10-K 处理。"
    bodies = ["AAA FY2021 有增长[E1]。"]
    assert note in run_writer(bodies, [note], inherited=True)["answer"]
    assert note in run_writer(bodies, [note], issuers=("AAA",))["answer"]
    assert note not in run_writer(bodies, [note], issuers=("AAA",), inherited=True)["answer"]
    omitted = "仅依据 AAA FY2021 年报；未重复增幅。"
    assert omitted in run_writer(bodies, [omitted])["answer"]
    assert omitted not in run_writer(bodies, [omitted], question="只看方向，别重复增幅。")["answer"]
