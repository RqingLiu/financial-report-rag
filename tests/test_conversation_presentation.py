import json
from types import SimpleNamespace

import pytest

from finrag.agent.conversation import prepare_research_turn
from finrag.agent.planner import Catalog
from finrag.agent.presentation import capture_presentation, format_request
from finrag.agent.state import Conversation, ConversationTurn, ResolvedIntent, TurnResult
from finrag.core.models import Block, Filing
from finrag.evaluation.conversation_live import execute_with_presentation, new_turn
from finrag.serving.config import ServingConfig


@pytest.mark.parametrize(
    "question,matched",
    [
        ("把上一轮结果改成两行表格，不要增加任何新事实。", True),
        ("Reformat the previous answer as a table, no new data.", True),
        ("把刚才结果整理成表格，再给出利润率，不要加新数据。", False),
        ("Reformat the previous answer as a table, no new data, except include forecasts.", False),
    ],
)
def test_format_route_uses_the_whole_request(question, matched):
    assert bool(format_request(question)) == matched


def previous_turn():
    filing = Filing(
        id="doc",
        ticker="ACME",
        cik=3,
        fiscal_year=2025,
        form="10-K",
        accession="record",
        period_end="2025-12-31",
        filed_at="2026-02-01",
        source_url="https://example.test",
        sha256="a" * 64,
    )
    text = "Alpha 100; Beta 20; Gamma guidance."
    block = Block(
        id="b",
        document_id="doc",
        ordinal=0,
        kind="table",
        section="Item 8",
        text=text,
        start=100,
        end=100 + len(text),
        locator={},
    )
    store = SimpleNamespace(
        catalog=lambda: Catalog([filing]),
        publication=lambda _: {"signature": "version1"},
        block_payloads=lambda ids: [{"payload": block.model_dump()}] if ids == ["b"] else [],
    )
    c = Conversation(id="scope", owner_id="owner", default_as_of="2026-03-01", created_at="test")
    first = new_turn(c, 1, {"turn_id": "t1", "message": "What are the results?"})
    statements = "Alpha was 100[E4]. Beta was 20[E4]. Gamma guidance was qualitative[E4]."
    snapshot = capture_presentation(
        {
            "agent": {"outcome": "answered"},
            "inputs": {"as_of": "2026-03-01"},
            "generation": {
                "structured_answer": {"sections": [{"status": "supported", "answer": statements}]}
            },
            "runtime_evidence": [
                {
                    "citation": "E4",
                    "document_id": "doc",
                    "chunk_id": "c",
                    "source_spans": [{"block_id": "b", "start": block.start, "end": block.end}],
                }
            ],
        },
        store,
    )
    assert snapshot
    first.status = "completed"
    first.result = TurnResult(outcome="answered", answer=statements, presentation=snapshot)
    second = new_turn(
        c,
        2,
        {
            "turn_id": "t2",
            "message": "Reformat the previous answer as a 2-row table, no new data.",
        },
    )
    return c, first, second, store


@pytest.mark.parametrize("invalid", [None, "publication", "cutoff", "rows", "unrequested_claim"])
def test_adapter_preserves_only_cited_verbatim_statements(invalid):
    c, first, second, store = previous_turn()
    if invalid == "cutoff":
        c.default_as_of = "2026-02-15"
    if invalid == "publication":
        store.publication = lambda _: {"signature": "replaced"}

    class Model:
        calls = 0

        def generate(self, messages, **kwargs):
            self.calls += 1
            assert kwargs["purpose"] == "select_presentation_rows"
            assert json.loads(messages[1]["content"])["statements"]["2"] == "Beta was 20[E4]."
            if invalid == "rows":
                return {"finish_reason": "stop", "answer": '{"rows":[2,2]}'}
            if invalid == "unrequested_claim":
                return {"finish_reason": "stop", "answer": '{"rows":[2,1],"claim":"Buy it"}'}
            return {"finish_reason": "stop", "answer": '{"rows":[2,1]}'}

    prepared = prepare_research_turn(c, second, [first], presentation_reuse=True)
    model = Model()
    trace = execute_with_presentation(
        prepared, second, ServingConfig(presentation_reuse=True), store, model, None
    )
    assert model.calls == (0 if invalid in {"publication", "cutoff"} else 1)
    assert "search_records" not in trace
    result = TurnResult.model_validate(trace["presentation_run_receipt"])
    if invalid:
        assert result.outcome == "clarification_required" and "runtime_evidence" not in trace
    else:
        assert result.outcome == "answered"
        assert result.answer.splitlines()[2:] == [
            "| Beta was 20. | [E1] |",
            "| Alpha was 100. | [E1] |",
        ]
        assert result.citation_map == {
            "E1": {"source_turn_id": "t1", "previous_id": "E4", "document_id": "doc"}
        }
        assert trace["runtime_evidence"][0]["text"].startswith("Alpha 100")


def test_scope_patch_and_nonadjacent_or_other_conversation_are_ineligible():
    c, first, second, _ = previous_turn()
    assert not prepare_research_turn(c, second, [first]).table_request
    assert prepare_research_turn(c, second, [first], presentation_reuse=True).presentation_prior
    second.sequence = 3
    assert not prepare_research_turn(c, second, [first], presentation_reuse=True).presentation_prior
    second.sequence = 2
    first.conversation_id = "other"
    assert not prepare_research_turn(c, second, [first], presentation_reuse=True).presentation_prior
    second.input.scope_patch.set.ticker = "OTHER"
    assert not prepare_research_turn(c, second, [first], presentation_reuse=True).table_request


def test_reformatting_preserves_research_focus_without_extending_history():
    c, first, formatting, store = previous_turn()
    first.result.resolved_intent = ResolvedIntent(
        question="What are the ACME FY2025 results?", tickers=["ACME"], fact_years=[2025],
    )
    first.result.report_document_ids = ["doc", "other-eligible-report"]
    formatting.input.raw_message = "Reformat the previous answer as a 3-row table, no new data."
    cfg = ServingConfig(presentation_reuse=True)

    def render(turn, history):
        prepared = prepare_research_turn(c, turn, history, presentation_reuse=True)
        # All three saved rows already satisfy the request. No model is available.
        trace = execute_with_presentation(prepared, turn, cfg, store, None, None)
        turn.status = "completed"
        turn.result = TurnResult.model_validate(trace["presentation_run_receipt"])
        assert turn.result.outcome == "answered"
        assert turn.result.report_document_ids == ["doc"]
        return ConversationTurn.model_validate_json(turn.model_dump_json())

    formatted = render(formatting, [first])
    followup = new_turn(c, 3, {"turn_id": "t3", "message": "And what about revenue?"})
    prepared = prepare_research_turn(c, followup, [first, formatted], presentation_reuse=True)
    ctx = prepared.planning_context
    assert [t.turn_id for t in ctx.recent_users] == [first.id, formatted.id]
    assert ctx.latest_focus_turn_id == first.id and ctx.latest_focus == first.result.resolved_intent
    assert ctx.prior_report_ids == first.result.report_document_ids
    assert formatted.result.citation_map["E1"]["source_turn_id"] == first.id

    followup.input.interaction = "topic_switch"
    new_context = prepare_research_turn(c, followup, [first, formatted]).planning_context
    assert not new_context.recent_users and not new_context.prior_report_ids
    assert new_context.latest_focus is None

    repeats = new_turn(c, 3, {"turn_id": "t3", "message": formatting.input.raw_message})
    repeated = render(repeats, [first, formatted])
    later = new_turn(c, 4, {"turn_id": "t4", "message": "And what about revenue?"})
    expired = prepare_research_turn(c, later, [first, formatted, repeated]).planning_context
    assert [t.turn_id for t in expired.recent_users] == [formatted.id, repeated.id]
    assert expired.latest_focus is None and not expired.prior_report_ids


@pytest.mark.parametrize("count", [13, 24, 25])
def test_multi_source_capture_respects_shared_bound(count):
    _, _, _, store = previous_turn()
    sources = [
        {"citation": f"E{i}", "document_id": "doc", "chunk_id": f"chunk-{i}",
         "source_spans": [{"block_id": "b", "start": 100, "end": 110}]}
        for i in range(1, count + 1)
    ]
    text = "Multiple references " + "".join(f"[E{i}]" for i in range(1, count + 1)) + "。\n[E1]"
    snapshot = capture_presentation({
        "agent": {"outcome": "answered"}, "inputs": {"as_of": "2026-03-01"},
        "generation": {"structured_answer": {"sections": [{"status": "supported", "answer": text}]}},
        "runtime_evidence": sources,
    }, store)
    if count > 24:
        assert snapshot is None
    else:
        assert len(snapshot.citations) == count
        assert snapshot.statements == [text.removesuffix("\n[E1]")]


def test_formatting_keeps_joint_citations_and_uncited_caveats_intact():
    from finrag.agent.presentation import presentation_rows

    for text in ("Sales rose; costs rose[E1].", "Sales rose[E1]; unaudited.", "Sales rose[E1]; [E2]."):
        assert presentation_rows([text]) == [text]
    assert presentation_rows(["A[E1]; B[E2]"] * 13) == []


def test_independently_cited_clauses_are_candidates_before_count_shortcut():
    c, first, second, store = previous_turn()
    first.result.presentation.statements = ["Alpha sold 100[E4]；Beta shipped 20[E4].", "Gamma forecast[E4]."]

    class Model:
        def generate(self, messages, **kwargs):
            assert json.loads(messages[1]["content"])["statements"] == {
                "1": "Alpha sold 100[E4]", "2": "Beta shipped 20[E4].", "3": "Gamma forecast[E4].",
            }
            return {"finish_reason": "stop", "answer": '{"rows":[1,2]}'}

    prepared = prepare_research_turn(c, second, [first], presentation_reuse=True)
    trace = execute_with_presentation(prepared, second, ServingConfig(presentation_reuse=True), store, Model(), None)
    result = TurnResult.model_validate(trace["presentation_run_receipt"])
    assert result.answer.splitlines()[2:] == ["| Alpha sold 100 | [E1] |", "| Beta shipped 20. | [E1] |"]
    assert len(first.result.presentation.statements) == 2


def test_adjacent_citation_belongs_to_the_previous_sentence():
    from finrag.agent.presentation import SENTENCE

    assert SENTENCE.split("Sales rose。 [E4][E5]") == ["Sales rose。 [E4][E5]"]
    assert SENTENCE.split("Sales rose。\n[E4]") == ["Sales rose。", "[E4]"]
