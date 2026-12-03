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
