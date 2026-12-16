import json
import signal
import time
from types import SimpleNamespace

import pytest
from test_need_context import hit, inputs

from finrag.agent.planner import PipelineConfig, PlanRejected
from finrag.agent.policy import PolicyStop
from finrag.agent.state import Outcome
from finrag.answering.generation import answer_messages
from finrag.core.deadlines import DeadlineLLM
from finrag.core.models import Block
from finrag.core.tracing import Trace
from finrag.providers.llm import Budget, BudgetExceeded, ProviderFailure
from finrag.retrieval import rerank, selection
from finrag.retrieval.evidence import compact_source, prompt_tokens, select_reranked
from finrag.retrieval.rerank import (
    COMPACT_RERANK_VERSION,
    RERANK_VERSION,
    compact_output_limit,
    grade_candidates,
    inspect_grades,
    rerank_messages,
    source_lines,
    validate_grades,
)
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


@pytest.mark.parametrize("compact", [False, True])
def test_singleton_is_one_exact_source_line_and_keeps_all_guards(compact):
    row = {"i": 0, "s": 3, "n": ["n1"], "l": [[2]]}
    if not compact:
        row["r"] = "Relevant"
    candidates = [{"chunk_id": "c", "lines": ["first", "second"]}]

    def check(*entries):
        return inspect_grades(json.dumps({"scores": entries}), candidates, {"n1"}, compact=compact)

    valid, issues = check(row)
    assert valid["c"]["l"] == [(2, 2)] and not issues
    assert not check(row, row)[0]
    assert not check({**row, "n": ["unknown"]})[0]
    for bad in [[[3]], [[0]], [[True]], [["2"]], [2], [[1.0]], [[1, 2, 2]], [[]], [[2, 1]]]:
        assert not check({**row, "l": bad})[0]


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


@pytest.mark.parametrize("last_line, expected", [(1, ["good"]), (2, ["good"]), (20, [])])
def test_rerank_range_recovery_keeps_intact_source_and_quarantines_other_errors(monkeypatch, tmp_path, last_line, expected):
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
                    "l": [[last_line, last_line]],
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
    assert [e["chunk_id"] for e in evidence] == expected
    rerank, context = trace.data["stages"]
    rejected = rerank["outputs"]["event"][0]["candidate_issues"]
    assert [row["chunk_id"] for row in rejected] == (["bad"] if last_line == 1 else ["bad", "good"])
    if last_line == 2:
        assert rerank["outputs"]["range_recovery_candidate"] == "good"
        assert "good" not in rerank["outputs"]["scores"]
        assert context["outputs"]["decisions"][0]["selection_method"] == "intact_source_after_invalid_rerank_range"
    assert context["inputs"]["candidate_ids"] == expected
    serialized = json.dumps(answer_messages({**payload, "runtime_evidence": evidence}))
    assert "Similar metric without adequate evidence" not in serialized


@pytest.mark.parametrize("minimum, expected", [(1, ["result", "background"]), (2, ["result"])])
def test_llm_context_grade_floor_preserves_shortlist(monkeypatch, tmp_path, minimum, expected):
    monkeypatch.setattr(selection, "ROOT", tmp_path)
    filing, plan = inputs()
    hits = [hit("result", "Revenue 100"), hit("background", "Industry overview")]
    blocks = {
        h.chunk.id: Block(
            id=h.chunk.id, document_id=filing.id, ordinal=i, kind="text",
            section=h.chunk.section, text=h.chunk.text, start=0, end=len(h.chunk.text), locator={},
        )
        for i, h in enumerate(hits)
    }
    grade_rows = {
        "result": {"s": 4, "n": ["n1"], "l": [[1, 1]], "r": "Revenue result"},
        "background": {"s": 1, "n": [], "l": [], "r": "General background"},
    }

    def grade(_inputs, _plan, candidates, *_, budget_fallback, compact_response, compact_lines):
        assert not budget_fallback and not compact_response and not compact_lines
        assert [c["chunk_id"] for c in candidates] == ["result", "background"]
        return grade_rows, []

    monkeypatch.setattr(selection, "grade_candidates", grade)
    store = SimpleNamespace(blocks=lambda ids: {key: blocks[key] for key in ids})
    trace = Trace("test-context-floor", data()["inputs"])
    _, _, evidence, meta = selection.select_context(
        {**data(), "query_id": "test-context-floor"}, plan, hits, store,
        SimpleNamespace(by_id={filing.id: filing}), ServingConfig(rerank_min_context_grade=minimum),
        None, None, trace,
    )
    assert [e["chunk_id"] for e in evidence] == expected
    blocked = [d["parent_chunk_id"] for d in meta["decisions"] if d["decision"] == "below_context_grade"]
    assert blocked == ([] if minimum == 1 else ["background"])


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
def test_rerank_budget_fallback_keeps_old_grades_and_reads_later_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(rerank, "make_batches", lambda candidates: ([c] for c in candidates))
    d = data()
    candidates = [
        {"chunk_id": name, "lines": [name], "source": {}} for name in ["first", "stopped", "cached", "skip"]
    ]
    cache, logs = tmp_path / "cache", tmp_path / "logs"

    class Model:
        def __init__(self, failure=None):
            self.calls = 0
            self.failure = failure

        def generate(self, *_args, **_kwargs):
            self.calls += 1
            if self.failure:
                raise self.failure
            return {
                "finish_reason": "stop", "peak_list_cost_usd": "0",
                "answer": json.dumps({"scores": [{"i": 0, "s": 4, "n": ["n1"], "l": [[1, 1]], "r": "evidence"}]}),
            }

    grade_candidates(d["inputs"], d["plan"], [candidates[2]], Model(), cache, logs)

    class BudgetStop(Model):
        def generate(self, *args, **kwargs):
            if self.calls == 1:
                self.failure = BudgetExceeded("batch_budget_exhausted")
            return super().generate(*args, **kwargs)

    model = BudgetStop()
    grades, events = grade_candidates(
        d["inputs"], d["plan"], candidates, model, cache, logs, budget_fallback=True
    )
    assert model.calls == 2
    assert set(grades) == {"first", "cached"}
    assert [e.get("ungraded_candidate_ids") for e in events] == [None, ["stopped"], None, ["skip"]]
    assert events[2]["cached"] is True

    for failure in (
        ProviderFailure("transport_failure_billing_unknown"),
        PolicyStop("request_cancelled", Outcome.CANCELLED),
        PolicyStop("request_deadline_exceeded", Outcome.TIMEOUT),
        PolicyStop("provider_call_budget_exhausted", Outcome.BUDGET),
    ):
        with pytest.raises(type(failure), match=str(failure)):
            grade_candidates(
                d["inputs"], d["plan"], candidates, Model(failure), tmp_path / "empty",
                tmp_path / "other", budget_fallback=True,
            )


def test_context_does_not_relabel_rejected_scores_as_ungraded(monkeypatch, tmp_path):
    monkeypatch.setattr(selection, "ROOT", tmp_path)
    filing, plan = inputs()
    hits = [hit(name, text) for name, text in [
        ("coarse", "Current assets 18"), ("rejected", "A heading"), ("graded", "Revenue 25")
    ]]
    blocks = {
        h.chunk.id: Block(
            id=h.chunk.id, document_id=filing.id, ordinal=i, kind="text", section=h.chunk.section,
            text=h.chunk.text, start=0, end=len(h.chunk.text), locator={},
        )
        for i, h in enumerate(hits)
    }
    monkeypatch.setattr(selection, "grade_candidates", lambda *_, **_kw: (
        {"graded": {"s": 4, "n": ["n1"], "l": [[1, 1]]}, "rejected": {"s": 0, "n": [], "l": []}},
        [{"ungraded_candidate_ids": ["coarse"]}],
    ))
    trace = Trace("budget-fallback-test", data()["inputs"])
    _, _, evidence, meta = selection.select_context(
        {**data(), "query_id": trace.data["query_id"]}, plan, hits,
        SimpleNamespace(blocks=lambda ids: {k: blocks[k] for k in ids}),
        SimpleNamespace(by_id={filing.id: filing}),
        ServingConfig(rerank_min_context_grade=2, rerank_budget_fallback=True), None, None, trace,
    )
    assert [e["chunk_id"] for e in evidence] == ["graded", "coarse"]
    selected = [d for d in meta["decisions"] if d["decision"] == "selected"]
    assert selected[1]["selection_method"] == "coarse_budget_fallback" and "grade" not in selected[1]


def test_compact_response_has_its_own_contract_and_bounded_repair(tmp_path):
    d = data()
    candidates = [{"chunk_id": "b", "lines": ["Revenue 100"], "source": {}}]
    row = {"i": 0, "s": 4, "n": ["n1"], "l": [[1, 1]]}
    compact = json.dumps({"scores": [row]})
    descriptive = json.dumps({"scores": [{**row, "r": "Direct"}]})
    assert validate_grades(compact, candidates, {"n1"}, compact=True)["b"]["s"] == 4
    with pytest.raises(PlanRejected, match="rerank_schema_invalid"):
        validate_grades(compact, candidates, {"n1"})
    with pytest.raises(PlanRejected, match="rerank_schema_invalid"):
        validate_grades(descriptive, candidates, {"n1"}, compact=True)

    class Model:
        def __init__(self):
            self.calls = []

        def generate(self, messages, max_tokens, **_):
            self.calls.append((messages, max_tokens))
            return {"answer": compact, "finish_reason": "length" if len(self.calls) == 1 else "stop",
                    "peak_list_cost_usd": "0"}

    model = Model()
    args = (d["inputs"], d["plan"], candidates, model, tmp_path / "cache", tmp_path / "logs")
    grades, events = grade_candidates(*args, compact_response=True)
    assert grades["b"]["s"] == 4 and "r" not in grades["b"]
    assert [x[1] for x in model.calls] == [compact_output_limit(1), 4096]
    assert events[0]["protocol"] == COMPACT_RERANK_VERSION
    assert grade_candidates(*args, compact_response=True)[1][0]["cached"]
    assert len(model.calls) == 2


def test_compact_mode_reuses_valid_older_paid_judgments(tmp_path):
    d = data()
    candidates = [{"chunk_id": "b", "lines": ["Revenue 100"], "source": {}}]

    class Model:
        def generate(self, _messages, max_tokens, **_):
            assert max_tokens == 4096
            return {
                "answer": json.dumps({"scores": [{"i": 0, "s": 4, "n": ["n1"], "l": [[1, 1]], "r": "Fact"}]}),
                "finish_reason": "stop", "peak_list_cost_usd": "0",
            }

    args = (d["inputs"], d["plan"], candidates, Model(), tmp_path / "cache", tmp_path / "logs")
    old, _ = grade_candidates(*args)
    reused, events = grade_candidates(*args, compact_response=True)
    assert old == reused
    assert events[0]["cached"] and events[0]["protocol"] == RERANK_VERSION


def test_ordered_line_encoding_preserves_empty_lines_and_offsets():
    d = data()
    candidates = [{"chunk_id": "b", "lines": ["Revenue 100\n", "", "Costs 12"], "source": {}}]
    args = (d["inputs"], d["plan"], candidates)
    legacy = json.loads(rerank_messages(*args)[1]["content"])
    ordered = json.loads(rerank_messages(*args, compact=True, compact_lines=True)[1]["content"])
    for row in ordered["candidates"]:
        row["lines"] = [{"line": i, "text": text} for i, text in enumerate(row["lines"], 1)]
    assert ordered == legacy
    with pytest.raises(ValueError):
        ServingConfig(rerank_compact_lines=True)


@pytest.mark.parametrize("variant", ["verified", "full_precedence", "changed_receipt", "missing_need"])
def test_partial_receipt_reuse_keeps_quarantine_and_prefers_complete_cache(tmp_path, variant):
    request = data()
    plan = request["plan"]
    plan["needs"].append({**plan["needs"][0], "id": "n2"})
    candidate = [
        {"chunk_id": key, "source": {"ticker": "NEWCO"}, "lines": [key]}
        for key in ("supported-one", "supported-two", "unusable")
    ]
    complete = [
        {"i": i, "s": 4, "n": ["n1" if i == 0 else "n2"], "l": [[1, 1]], "r": "verified"}
        for i in range(3)
    ]
    partial = [*complete[:2], {**complete[2], "l": []}]
    if variant == "missing_need":
        partial[1] = {**partial[1], "n": ["n1"]}

    class Model:
        def __init__(self, rows):
            self.rows = rows
            self.calls = 0

        def generate(self, messages, **kwargs):
            self.calls += 1
            if "Only output" in messages[0]["content"]:
                rows = [{k: v for k, v in item.items() if k != "r"} for item in self.rows]
            else:
                rows = self.rows
            return {"answer": json.dumps({"scores": rows}), "finish_reason": "stop", "peak_list_cost_usd": "0"}

    cache = tmp_path / "cache"
    original, fresh = Model(partial), Model(complete)
    old, event = grade_candidates(
        request["inputs"], plan, candidate, original,
        cache, tmp_path / "original-logs", verified_partial_reuse=True,
    )
    assert original.calls == 1 and len(old) == 2
    assert event[0]["candidate_issues"][0]["chunk_id"] == "unusable"
    receipts = list((cache / "validated-partial").glob("*.json"))
    if variant == "missing_need":
        assert not receipts
    else:
        receipt, = receipts
        if variant == "changed_receipt":
            record = json.loads(receipt.read_bytes())
            record["candidate_chunk_ids"][1] = "different"
            receipt.write_text(json.dumps(record))
        elif variant == "full_precedence":
            grade_candidates(
                request["inputs"], plan, candidate, Model(complete),
                cache, tmp_path / "new-logs",
            )
    result, new_event = grade_candidates(
        request["inputs"], plan, candidate, fresh,
        cache, tmp_path / "compact-logs",
        verified_partial_reuse=True, compact_response=True, compact_lines=True,
    )
    if variant == "verified":
        assert fresh.calls == 0 and result == old
        assert new_event[0]["cache_reuse"] == "validated_partial"
        assert new_event[0]["candidate_issues"] == event[0]["candidate_issues"]
    elif variant == "full_precedence":
        assert fresh.calls == 0 and len(result) == 3
        assert new_event[0]["cached"] and "candidate_issues" not in new_event[0]
    else:
        assert fresh.calls == 1 and len(result) == 3
        assert not new_event[0]["cached"]


@pytest.mark.parametrize("isolated", [False, True])
def test_panel_ledger_preserves_rerank_fallback_across_runtime_snapshots(tmp_path, isolated, monkeypatch):
    import importlib.util
    from concurrent.futures import ThreadPoolExecutor
    from decimal import Decimal

    from finrag.evaluation.panel_budget import panel_budget
    from finrag.providers import llm

    accounting = llm
    if isolated:
        spec = importlib.util.spec_from_file_location("alternate_ledger", llm.__file__)
        accounting = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(accounting)
        assert accounting.BudgetExceeded is not BudgetExceeded
    budget = panel_budget(tmp_path / "trial.jsonl", account="deepseek", stop="1", authorization="1",
                          scope_id="test", limit=".03", accounting=accounting)
    with ThreadPoolExecutor(max_workers=1) as pool:
        held = pool.submit(budget.reserve, ".018", "deepseek", "supervisor_planning").result()
    assert Decimal(budget.snapshot()["batch"]["unresolved_usd"]) == Decimal(".018")

    class Model:
        def generate(self, messages, *, purpose, **kwargs):
            budget.reserve(".025", "deepseek", purpose)
            pytest.fail("a denied call must never reach transport")

    def attempt(allow):
        return grade_candidates(
            {"original_question": "policy?", "reading_context": "", "confirmed_context": {}, "as_of": "2025-10-01"},
            {"companies": [], "needs": [{"id": "policy"}]},
            [{"chunk_id": "a", "source": {}, "lines": ["policy"]}], Model(),
            tmp_path / "cache", tmp_path / "logs", budget_fallback=allow,
        )

    grades, events = attempt(True)
    assert grades == {} and events[0]["method"] == "coarse_budget_fallback"
    assert events[0]["ungraded_candidate_ids"] == ["a"]
    with pytest.raises(BudgetExceeded) as denied:
        attempt(False)
    assert denied.value.code == "batch_budget_exhausted"
    assert Decimal(denied.value.reservation["available_usd"]) == Decimal(".012")
    budget.settle(held, ".004", {})
    assert Decimal(budget.snapshot()["batch"]["known_usd"]) == Decimal(".004")
    assert Decimal(budget.snapshot()["batch"]["unresolved_usd"]) == 0

    def fail(*args, **kwargs):
        raise accounting.ProviderFailure("upstream_unavailable", 503)

    monkeypatch.setattr(accounting.Budget, "reserve", fail)
    with pytest.raises(ProviderFailure, match="upstream_unavailable") as failure:
        attempt(True)
    assert failure.value.status_code == 503
