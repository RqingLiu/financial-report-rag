import json
from copy import deepcopy

import pytest

from finrag.agent.planner import PlanRejected
from finrag.answering.calculations import prepare_calculations
from finrag.answering.generation import answer_messages, generate_answer
from finrag.ingestion.chunk import token_count


def payload():
    return {
        "inputs": {
            "original_question": "Compare FY2025 with FY2024",
            "reading_context": "Amounts in USD millions",
            "confirmed_context": {"ticker": "NOVA", "report_years": [2025]},
            "as_of": "2026-04-01",
        },
        "plan": {
            "needs": [
                {
                    "id": "n1",
                    "description": "Revenue change",
                    "source_quote": "Compare FY2025 with FY2024",
                }
            ],
            "tasks": [{"id": "t1", "dense_queries": ["INTERNAL_QUERY"], "keywords": ["internal"]}],
            "period_basis": "fact_fy",
            "excluded_tickers": ["PREVIOUS"],
            "limitations": ["Comparable periods"],
            "companies": [{"ticker": "NOVA", "report_years": [2025]}],
        },
        "conversation_resolution": {
            "intent": {"metric": "net revenue", "fact_years": [2025, 2024]}
        },
        "runtime_evidence": [
            {
                "citation": "E1",
                "ticker": "NOVA",
                "document_id": "doc",
                "fiscal_year": 2025,
                "period_end": "2025-12-31",
                "filed_at": "2026-02-01",
                "text": "Net revenue | 100 | 90",
                "chunk_id": "INTERNAL_CHUNK",
                "source_spans": [{"block_id": "b1", "start": 20, "end": 55}],
                "source_url": "https://example.test/filing",
            }
        ],
    }


def test_projection_preserves_financial_scope_citations_evidence_and_results():
    data = payload()
    data["calculation_results"] = {
        "results": [{"value": "10", "unit": "USD_million", "citations": ["E1"]}]
    }
    original = deepcopy(data)
    full, projected = [
        json.loads(answer_messages(data, compact_payload=mode)[1]["content"])
        for mode in (False, True)
    ]
    assert full["plan"].pop("tasks") == original["plan"]["tasks"]
    for key in ("chunk_id", "source_spans", "source_url"):
        assert full["evidence"][0].pop(key) == original["runtime_evidence"][0][key]
    assert full == projected and data == original
    assert "INTERNAL_QUERY" not in json.dumps(projected)


def test_projected_generation_applies_actual_cap_and_validates_the_repair():
    data = payload()

    class Model:
        calls = 0

        def generate(self, messages, *, purpose, **_):
            self.calls += 1
            user = json.loads(messages[1]["content"])
            assert "tasks" not in user["plan"] and "source_spans" not in user["evidence"][0]
            assert "原问" in messages[0]["content"]
            citation = "E2" if purpose == "planned_answer" else "E1"
            result = {
                "sections": [
                    {
                        "need_id": "n1",
                        "status": "supported",
                        "answer": f"Increase of 10[{citation}]",
                        "citations": [citation],
                        "missing_evidence": [],
                    }
                ],
                "limitations": [],
            }
            return {"finish_reason": "stop", "answer": json.dumps(result)}

    model = Model()
    exact = token_count(json.dumps(answer_messages(data, compact_payload=True), ensure_ascii=False))
    with pytest.raises(PlanRejected, match="answer_prompt_limit"):
        generate_answer(data, model, full_prompt_tokens=exact - 1, compact_payload=True)
    assert model.calls == 0
    result = generate_answer(data, model, compact_payload=True)
    assert model.calls == 2 and result["prompt_version"].endswith("-compact-payload-v1")
    assert result["attempts"][0]["validation_error"] == "answer_invalid_citation"
    assert "Increase of 10[E1]" in result["answer"]


def test_projected_calculation_uses_the_same_literal_operand_checks():
    data = payload()

    class Calculate:
        def generate(self, messages, **_):
            user = json.loads(messages[1]["content"])
            assert "source_spans" not in user["evidence"][0]
            assert user["evidence"][0]["text"] == data["runtime_evidence"][0]["text"]
            worksheet = {
                "values": [
                    {
                        "id": "current",
                        "value": "100",
                        "citation": "E1",
                        "quote": "100",
                        "unit": "USD_million",
                        "label": "FY2025 revenue",
                    },
                    {
                        "id": "previous",
                        "value": "90",
                        "citation": "E1",
                        "quote": "90",
                        "unit": "USD_million",
                        "label": "FY2024 revenue",
                    },
                ],
                "calculations": [
                    {
                        "id": "change",
                        "expression": "current-previous",
                        "unit": "USD_million",
                        "label": "Change in revenue",
                    }
                ],
            }
            return {"finish_reason": "stop", "answer": json.dumps(worksheet)}

    results, audit = prepare_calculations(data, Calculate(), compact_payload=True)
    assert not audit["rejected"] and results["results"][0]["value"] == "10"


@pytest.mark.parametrize("failure", ["isolated", "changed", "dependent", "unknown", "mixed"])
def test_cross_issuer_isolation_never_transfers_support(failure):
    from unittest.mock import Mock

    data = payload()
    for i, name in enumerate(("NOVA", "HALO")):
        key = "n" + str(i + 1)
        if i:
            data["plan"]["needs"].append(dict(data["plan"]["needs"][0], id=key))
            data["plan"]["tasks"].append(dict(data["plan"]["tasks"][0], id="t2"))
            data["runtime_evidence"].append(dict(data["runtime_evidence"][0], ticker=name, citation="E2"))
        data["plan"]["tasks"][i].update(tickers=[name], need_ids=[key])
    if failure == "dependent":
        data["plan"]["tasks"][1]["depends_on"] = ["t1"]
    model = Mock()

    def draft(repair):
        text = "NOVA sales 100[E1]."
        if failure == "changed" and repair:
            text = "NOVA sales 200[E1]."
        if failure == "mixed":
            text = "NOVA exceeds HALO[E1]."
        peer = "HALO sales 80[E2], NOVA 100[E1]." if failure != "unknown" else "HALO [E8]."
        return {"finish_reason": "stop", "answer": json.dumps({"sections": [
            {"need_id": "n1", "status": "supported", "answer": text, "missing_evidence": []},
            {"need_id": "n2", "status": "supported", "answer": peer, "missing_evidence": []},
        ], "limitations": ["Unused joint conclusion"]})}

    model.generate.side_effect = [draft(False), draft(True)]
    if failure == "isolated":
        result = generate_answer(data, model)
        assert result["isolated_needs"] == ["n2"]
        assert "NOVA sales 100[E1]." in result["answer"]
        assert "80[E2]" not in result["answer"] and "Unused joint" not in result["answer"]
        assert result["structured_answer"]["sections"][1]["status"] == "missing"
        assert "80[E2]" in result["raw_json_answer"]
    else:
        with pytest.raises(PlanRejected):
            generate_answer(data, model)
    assert model.generate.call_count == 2


@pytest.mark.parametrize("proof", ["wrong_measure", "uncited", "annual", "fabrication", "direct"])
def test_onset_requires_same_series_and_cited_period(proof):
    from unittest.mock import Mock

    data = payload()
    data["inputs"]["original_question"] = "When did net revenue begin to decline?"
    data["conversation_resolution"]["intent"]["onset_measures"] = {"n1": "net revenue"}
    claim = "Net revenue began declining in the second quarter."
    source = {"wrong_measure": "Orders began declining in the second quarter.",
              "annual": "Net revenue declined during the year."}.get(proof, claim)
    data["runtime_evidence"][0]["text"] = source if proof not in {"uncited", "fabrication"} else "Annual totals"
    if proof == "uncited":
        data["runtime_evidence"].append(dict(data["runtime_evidence"][0], citation="E2", text=claim))
    section = {"need_id": "n1", "status": "supported", "answer": "Q2[E1]", "onset_excerpt": source,
               "missing_evidence": []}
    model = Mock()
    model.generate.side_effect = [{"finish_reason": "stop", "answer": json.dumps({"sections": [entry]})}
                                  for entry in (section, {"need_id": "n1", "status": "partial",
                                    "answer": "Cannot date the decline from annual data [E1].",
                                    "missing_evidence": ["Quarterly series"]})]
    result = generate_answer(data, model)
    assert model.generate.call_count == (1 if proof == "direct" else 2)
    assert ("Q2[E1]" in result["answer"]) == (proof == "direct")


@pytest.mark.parametrize("shared", [False, True])
def test_gap_label_must_be_lossless(shared):
    from finrag.answering.generation import parse_answer

    section = {"status": "partial", "answer": "Only the year is known [E1].",
               "missing_evidence": [{"id": "sales", "missing": "Monthly revenue"}]}
    section.update({"need_ids": ["sales"]} if shared else {"need_id": "sales"})

    def parse():
        return parse_answer({"finish_reason": "stop", "answer": json.dumps({"sections": [section]})},
                            shared=shared)

    assert parse().sections[0].missing_evidence == ["Monthly revenue"]
    assert section["missing_evidence"][0]["id"] == "sales"
    if shared:
        section["status"] = "supported"
        with pytest.raises(PlanRejected, match="supported_with_gaps"):
            parse().per_need()
        section.update(status="partial", need_ids=["sales", "expenses"])
        with pytest.raises(PlanRejected, match="answer_schema_invalid"):
            parse()
        section["need_ids"] = ["sales"]
    for gap in [{"missing": "X"}, {"id": "expenses", "missing": "X"},
                {"id": "sales", "missing": "X", "other": 1},
                {"id": "sales", "missing": "   "}, {"id": "sales", "missing": 1}]:
        section["missing_evidence"] = ["Other gap", gap]
        with pytest.raises(PlanRejected, match="answer_schema_invalid"):
            parse()


@pytest.mark.parametrize("mode", ["other_event", "wrong_period", "partial_event", "quoted_other", "correct"])
def test_omitted_timing_hint_cannot_authorize_event_as_series_start(mode):
    from unittest.mock import Mock

    data = payload()
    data["inputs"]["original_question"] = "In which quarter did net revenue start falling?"
    quote = ("Net revenue began falling in the third quarter." if mode in {"wrong_period", "correct"}
             else "A third quarter charge affected net revenue.")
    data["runtime_evidence"][0]["text"] = quote
    answer = "The decline started in " + ("Q2" if mode == "wrong_period" else "Q3") + " [E1]."
    section = {"need_id": "n1", "status": "supported", "answer": answer, "missing_evidence": []}
    if mode == "partial_event":
        section.update(status="partial", missing_evidence=["Interim figures unavailable"])
    if mode not in ("other_event", "partial_event"):
        section["onset_excerpt"] = quote
    model = Mock()
    model.generate.return_value = {"finish_reason": "stop", "answer": json.dumps({"sections": [section]})}
    result = generate_answer(data, model)
    assert model.generate.call_count == (1 if mode == "correct" else 2)
    assert (answer in result["answer"]) == (mode == "correct")
    if mode != "correct":
        assert result["structured_answer"]["sections"][0]["status"] == "missing"
        assert result["raw_json_answer"] == model.generate.return_value["answer"]


@pytest.mark.parametrize("answer", ["无法确定从哪一季度开始下滑。", "The quarter of onset is unknown."])
def test_missing_quarter_series_is_not_an_onset_claim(answer):
    from types import SimpleNamespace

    from finrag.answering.generation import validate_onsets

    section = SimpleNamespace(need_id="n", status="partial", answer=answer, onset_excerpt=None,
                              missing_evidence=["Comparable series (Q1–Q4)"])
    validate_onsets(SimpleNamespace(sections=[section], limitations=[]), {"n": "net sales"}, [])


@pytest.mark.parametrize("mode", [
    "followup", "peers", "initial", "unavailable", "default", "dependency", "unbound", "retained", "baseline",
])
@pytest.mark.parametrize("experimental", [False, True])
def test_writer_has_scope_without_independent_search_hints(mode, experimental):
    from unittest.mock import Mock

    data = payload()
    plan = data["plan"]
    plan.update(action="retrieve", as_of=data["inputs"]["as_of"], temporal_scope={"source": "reading_context"})
    task = plan["tasks"][0]
    task.update(need_ids=["n1"], tickers=["NOVA"], depends_on=[])
    resolved = data["conversation_resolution"]
    resolved["intent"]["history_source_turn_ids"] = ["prior"]
    if mode in ("initial", "peers"):
        resolved["intent"]["history_source_turn_ids"] = []
        plan["temporal_scope"]["source"] = "user_question"
    if mode == "peers":
        plan["companies"].append({"ticker": "PINE", "report_years": [2024]})
        task["tickers"].append("PINE")
    if mode == "unavailable":
        plan["unavailable_entities"] = ["missing"]
    if mode == "default":
        plan["temporal_scope"]["source"] = "catalog_default"
    if mode == "dependency":
        task["depends_on"] = ["earlier"]
    if mode == "unbound":
        task["need_ids"] = []
    if mode == "retained":
        resolved["retained_result_ids"] = ["retained"]
    if mode == "baseline":
        resolved["intent"]["comparison_source_turn_id"] = "prior"
    original = deepcopy(data)
    model = Mock()
    model.generate.return_value = {"finish_reason": "stop", "answer": json.dumps({"sections": [
        {"need_id": "n1", "status": "supported", "answer": "Net sales rose [E1].", "missing_evidence": []},
    ]})}
    expected = json.loads(answer_messages(data)[1]["content"])
    intervention = experimental and mode in ("followup", "peers")
    if intervention:
        expected["plan"]["tasks"][0].pop("dense_queries")
        expected["plan"]["tasks"][0].pop("keywords")
    for research in (False, True):
        options = {"experimental_writer": True} if experimental else {}
        result = generate_answer(data, model, research_view=research, **options)
        assert json.loads(result["messages"][1]["content"]) == expected
        assert ("delivery-scope" in result["prompt_version"]) == intervention
    assert data == original


@pytest.mark.parametrize("experimental", [False, True])
def test_cross_issuer_feedback_is_bound_to_sections_and_evidence(experimental):
    from unittest.mock import Mock

    data = payload()
    data["plan"]["companies"].append({"ticker": "WAVE", "report_years": [2024]})
    data["runtime_evidence"].append(dict(data["runtime_evidence"][0], ticker="WAVE", citation="E2"))
    data["plan"]["needs"] = [
        {"id": key, "description": key, "source_quote": key} for key in ("amounts", "cause", "basis")
    ]
    data["plan"]["tasks"] = [
        {"need_ids": ["amounts", "cause"], "tickers": ["NOVA"]},
        {"need_ids": ["amounts", "basis"], "tickers": ["WAVE"]},
    ]

    def draft(first):
        return {"finish_reason": "stop", "answer": json.dumps({"sections": [
            {"need_id": "amounts", "status": "supported", "answer": "NOVA [E1], WAVE [E2].", "missing_evidence": []},
            {"need_id": "cause", "status": "supported", "answer": "Driver [E2]." if first else "Driver [E1].",
             "missing_evidence": []},
            {"need_id": "basis", "status": "partial", "answer": "Scope [E2].",
             "missing_evidence": ["Unknown [E1]." if first else "Unknown."]},
        ]})}

    model = Mock()
    model.generate.side_effect = [draft(True), draft(False)]
    options = {"experimental_writer": True} if experimental else {}
    result = generate_answer(data, model, **options)
    expected = {"cause": ["E2"], "basis": ["E1"]}
    assert result["attempts"][0]["issuer_conflicts"] == expected
    assert (json.dumps(expected, ensure_ascii=False) in result["messages"][-1]["content"]) == experimental
    assert ("各公司按同一组" not in result["messages"][0]["content"]) == experimental
    assert ("issuer-focus-v3" if experimental else "issuer-focus-v2") in result["prompt_version"]
    assert result["structured_answer"]["sections"][2]["status"] == "partial"
    assert model.generate.call_count == 2


def test_single_disclosure_hides_the_search_title_only_after_validation():
    data = payload()
    data["plan"]["needs"][0]["description"] = "Private search objective"

    class Model:
        def generate(self, messages, **_):
            assert "Private search objective" in messages[-1]["content"]
            return {"finish_reason": "stop", "answer": json.dumps({
                "sections": [{"need_id": "n1", "status": "supported", "answer": "Increase of 10[E1]",
                              "citations": ["E1"], "missing_evidence": []}],
                "limitations": ["Comparable periods only"],
            })}

    full = generate_answer(data, Model())
    brief = generate_answer(data, Model(), hide_single_heading=True)
    assert full["answer"] == "### n1 — Private search objective\n\n" + brief["answer"]
    assert "Increase of 10[E1]" in brief["answer"] and "Comparable periods only" in brief["answer"]
    assert full["structured_answer"] == brief["structured_answer"]
