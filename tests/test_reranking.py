import json
import signal
import time
from types import SimpleNamespace

import pytest
from test_need_context import hit, inputs

from finrag.agent.planner import PipelineConfig, PlanRejected
from finrag.answering.generation import answer_messages
from finrag.core.deadlines import DeadlineLLM
from finrag.core.models import Block
from finrag.core.tracing import Trace
from finrag.providers.llm import Budget, BudgetExceeded, ProviderFailure
from finrag.retrieval import selection
from finrag.retrieval.evidence import compact_source, prompt_tokens, select_reranked
from finrag.retrieval.rerank import grade_candidates, inspect_grades, source_lines, validate_grades
from finrag.serving.config import ServingConfig


def data():
    _, plan = inputs()
    return {
        "inputs": {
            "original_question": "NEWCO facts",
            "reading_context": "",
            "confirmed_context": None,
            "as_of": "2026-10-11",
        },
        "plan": plan.model_dump(mode="json"),
        "reference": "GOLD_CANARY",
    }


def test_grade_ids_need_ids_and_source_lines_fail_closed():
    candidates = [{"chunk_id": "c", "lines": ["Revenue 100", "Cost 50"]}]
    valid = {"scores": [{"i": 0, "s": 4, "n": ["n1"], "l": [[1, 1]], "r": "direct"}]}
    assert validate_grades(json.dumps(valid), candidates, {"n1"})["c"]["s"] == 4
    valid["scores"][0]["l"] = [[1, 3]]
    with pytest.raises(PlanRejected, match="line_range_invalid"):
        validate_grades(json.dumps(valid), candidates, {"n1"})
    valid["scores"][0]["l"] = [[1, 1]]
    valid["scores"][0]["n"] = ["invented"]
    with pytest.raises(PlanRejected, match="unknown_or_duplicate_need"):
        validate_grades(json.dumps(valid), candidates, {"n1"})
    valid["scores"][0]["i"] = 2
    with pytest.raises(PlanRejected, match="candidate_ids_mismatch"):
        validate_grades(json.dumps(valid), candidates, {"n1"})


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"n": []}, "rerank_direct_without_need_or_lines"),
        ({"l": []}, "rerank_direct_without_need_or_lines"),
        ({"n": ["alien"]}, "rerank_unknown_or_duplicate_need"),
        ({"l": [[1, 2]]}, "rerank_line_range_invalid"),
        ({"s": "4"}, "rerank_schema_invalid"),
        ({"i": 5}, "rerank_candidate_ids_mismatch"),
        ({"i": True}, "rerank_candidate_ids_mismatch"),
    ],
)
def test_rerank_keeps_valid_rows_and_discards_invalid_rows(change, reason):
    good = {"i": 0, "s": 4, "n": ["n1"], "l": [[1, 1]], "r": "verified shape"}
    grades, issues = inspect_grades(
        json.dumps({"scores": [good, {**good, "i": 1, **change}]}),
        [{"chunk_id": key, "lines": [key]} for key in ("valid", "unsafe")],
        {"n1"},
    )
    assert grades == {"valid": {**good, "l": [(1, 1)]}}
    assert any(i.get("chunk_id") == "unsafe" and i["reason"] == reason for i in issues)


def test_rerank_quarantines_all_duplicate_judgments_and_never_caches_degraded_batch(tmp_path):
    d = data()
    candidates = [
        {"chunk_id": key, "source": {"ticker": "NEWCO"}, "lines": [key]}
        for key in ("duplicate", "valid", "missing")
    ]
    good = {"i": 1, "s": 4, "n": ["n1"], "l": [[1, 1]], "r": "valid"}
    raw = json.dumps({"scores": [{**good, "i": 0}, good, {**good, "i": 0, "s": 1}]})

    class LLM:
        calls = 0

        def generate(self, messages, **kwargs):
            self.calls += 1
            return {"answer": raw, "finish_reason": "stop", "peak_list_cost_usd": "0"}

    llm = LLM()
    grades, events = grade_candidates(
        d["inputs"], d["plan"], candidates, llm, tmp_path / "cache", tmp_path / "logs"
    )
    assert list(grades) == ["valid"]
    assert llm.calls == 1
    assert [issue["detail"] for issue in events[0]["candidate_issues"]] == [
        "duplicate_candidate_id",
        "missing_candidate_id",
    ]
    assert not list((tmp_path / "cache").glob("*.json"))
    saved = json.loads(next((tmp_path / "logs").glob("*.json")).read_text())
    assert saved["candidate_issues"] == events[0]["candidate_issues"]


@pytest.mark.parametrize("usable", [True, False])
def test_quarantined_rows_cannot_enter_answer_context(monkeypatch, tmp_path, usable):
    monkeypatch.setattr(selection, "ROOT", tmp_path)
    filing, plan = inputs()
    hits = [hit("bad", "Similar metric without adequate evidence"), hit("good", "Revenue 100")]
    blocks = {
        h.chunk.id: Block(
            id=h.chunk.id,
            document_id=filing.id,
            ordinal=i,
            kind="text",
            section=h.chunk.section,
            text=h.chunk.text,
            start=0,
            end=len(h.chunk.text),
            locator={},
        )
        for i, h in enumerate(hits)
    }
    store = SimpleNamespace(blocks=lambda keys: {key: blocks[key] for key in keys})
    catalog = SimpleNamespace(by_id={filing.id: filing})
    trace = Trace("test-request", data()["inputs"])
    payload = {**data(), "query_id": "test-request"}

    class Model:
        def generate(self, *args, **kwargs):
            scores = [
                {"i": 0, "s": 4, "n": [], "l": [], "r": "missing support"},
                {
                    "i": 1,
                    "s": 4,
                    "n": ["n1"],
                    "l": [[1, 1 if usable else 20]],
                    "r": "source range",
                },
            ]
            return {
                "answer": json.dumps({"scores": scores}),
                "finish_reason": "stop",
                "peak_list_cost_usd": "0",
            }

    _, _, evidence, _ = selection.select_context(
        payload, plan, hits, store, catalog, ServingConfig(), Model(), None, trace
    )
    expected = ["good"] if usable else []
    assert [e["chunk_id"] for e in evidence] == expected
    rerank, context = trace.data["stages"]
    rejected = rerank["outputs"]["event"][0]["candidate_issues"]
    assert [row["chunk_id"] for row in rejected] == (["bad"] if usable else ["bad", "good"])
    assert context["inputs"]["candidate_ids"] == expected
    serialized = json.dumps(answer_messages({**payload, "runtime_evidence": evidence}))
    assert "Similar metric without adequate evidence" not in serialized


def test_compaction_only_claims_actual_rows_and_keeps_headers():
    filing, _ = inputs()
    # Generic unseen issuer, opaque doc ID; no financial term list in extraction logic.
    text = "Year ended\n2025 | 2024\nUSD millions\nMetric | value\nRevenue | 100\nUnrelated | 777\n"
    h = hit("b", text)
    block = Block(
        id="b",
        document_id=h.chunk.document_id,
        ordinal=3,
        kind="table",
        section="Item 8",
        text=text,
        start=0,
        end=len(text),
        locator={},
    )
    compact, rendered = compact_source(h, {"l": [[5, 5]]}, {"b": block}, filing)
    assert "Revenue | 100" in rendered and "USD millions" in rendered
    assert "Unrelated | 777" not in rendered
    assert compact.chunk.id != h.chunk.id and not compact.expanded_spans
    assert all(s["end"] <= text.index("Unrelated") for s in compact.chunk.spans)
    for span in compact.chunk.spans:
        assert text[span["start"] : span["end"]] in rendered
    assert len(source_lines(h, {"b": block})) == 6


def test_cache_and_bounded_schema_repair_never_receive_reference_answer(tmp_path):
    d = data()
    candidates = [{"chunk_id": "c", "source": {"ticker": "NEWCO"}, "lines": ["Revenue 100"]}]

    class LLM:
        calls = 0

        def generate(self, messages, **kwargs):
            self.calls += 1
            assert "GOLD_CANARY" not in json.dumps(messages)
            return {
                "finish_reason": "stop",
                "peak_list_cost_usd": "0.001",
                "answer": json.dumps(
                    {"scores": [{"i": 0, "s": 4, "n": ["n1"], "l": [[1, 1]], "r": "direct"}]}
                ),
            }

    llm = LLM()
    args = (d["inputs"], d["plan"], candidates, llm, tmp_path / "cache", tmp_path / "logs")
    assert grade_candidates(*args)[0]["c"]["s"] == 4
    assert grade_candidates(*args)[1][0]["cached"] is True
    assert llm.calls == 1

    class Invalid(LLM):
        def generate(self, messages, **kwargs):
            self.calls += 1
            return {"finish_reason": "stop", "peak_list_cost_usd": "0.001", "answer": "{}"}

    bad = Invalid()
    with pytest.raises(PlanRejected, match="schema_invalid"):
        grade_candidates(
            d["inputs"], d["plan"], candidates, bad, tmp_path / "bad", tmp_path / "badlogs"
        )
    assert bad.calls == 2
    assert len(json.loads(next((tmp_path / "badlogs").glob("*.json")).read_text())["attempts"]) == 2


def test_full_prompt_cap_is_enforced_independently_of_evidence_cap():
    filing, _ = inputs()
    h = hit("b", "Requested fact is 100.")
    block = Block(
        id="b",
        document_id=h.chunk.document_id,
        ordinal=1,
        kind="text",
        section="Item 7",
        text=h.chunk.text,
        start=0,
        end=len(h.chunk.text),
        locator={},
    )
    d = data()
    assert "GOLD_CANARY" not in json.dumps(answer_messages({**d, "runtime_evidence": []}))
    grade = {"b": {"s": 4, "n": ["n1"], "l": [[1, 1]]}}
    selected, _, _, meta = select_reranked(
        [h],
        grade,
        {"b": block},
        None,
        {filing.id: filing},
        PipelineConfig(),
        d,
        evidence_cap=1000,
        prompt_cap=prompt_tokens(d, []),
        compact=True,
    )
    assert not selected and meta["evidence_tokens"] == 0
    assert meta["decisions"][0]["decision"] == "full_prompt_budget"


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="serial POSIX CLI deadline")
def test_absolute_deadline_restores_handler_and_keeps_unknown_charge_reserved(tmp_path):
    budget = Budget(tmp_path / "budget.jsonl", stop_usd="0.002")
    previous = signal.getsignal(signal.SIGALRM)

    class LLM:
        def generate(self, *args, **kwargs):
            budget.reserve("0.001", "mock", "timeout_test")
            time.sleep(1)

    with pytest.raises(ProviderFailure, match="absolute_deadline_billing_unknown"):
        DeadlineLLM(LLM(), seconds=0.01).generate([])
    assert signal.getsignal(signal.SIGALRM) == previous
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0
    assert budget.snapshot()["unresolved_reserved_usd"] == "0.001"
    with pytest.raises(BudgetExceeded):
        budget.reserve("0.001", "mock", "must_not_ignore_pending_charge")
