from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_planning import filing

from finrag.agent.conversation import prepare_research_turn
from finrag.agent.planner import Catalog
from finrag.agent.published_segment import BOUNDARY_REASON, MARGIN_REASON, SALES_REASON
from finrag.agent.segment_attribution import REASON, follow_attribution
from finrag.agent.state import Conversation, TurnResult
from finrag.core.models import Block
from finrag.evaluation.conversation_live import execute_with_presentation, new_turn
from finrag.serving.config import ServingConfig

LABEL = "Nova Services"


@pytest.fixture
def segment():
    doc = filing("NOVA", 2025, "2026-02-04").model_copy(
        update={"period_end": "2025-12-31", "sha256": "c" * 64}
    )
    contents = [
        ("text", "Item 8", "Nova Services segment consists of storage and messaging services."),
        ("text", "Item 8", "Information about the reportable segments (in millions):"),
        (
            "table", "Item 8",
            ("| Year Ended December 31,\n | 2024 | 2025\n"
            "Nova Services | |\nNet sales | $ | 200 | $ | 400\nOperating income | 30 | 80")
        ),
        (
            "text", "Item 7", ("Nova Services operating income increased $50 million from 2024 "
            "to 2025. The increase was primarily driven by additional subscriptions, partially "
            "offset by increased distribution costs.")
        ),
        (
            "text", "Item 7", ("Nova Services revenues increased $200 million from 2024 to 2025, "
            "mainly driven by storage subscriptions.")
        ),
    ]
    blocks = [
        Block(
            id=str(i), document_id=doc.id, ordinal=i, kind=kind, section=section, text=text,
            start=1000 * i, end=1000 * i + len(text), locator={},
        )
        for i, (kind, section, text) in enumerate(contents)
    ]
    rows = {b.id: {"payload": b.model_dump()} for b in blocks}
    reads = []

    def read(doc_id, label, keys):
        assert (doc_id, label) == (doc.id, LABEL)
        reads.append(tuple(keys))
        return [rows[key] for key in keys]

    catalog = Catalog([doc], segment_labels={doc.id: {LABEL: "nova:ServicesMember"}})
    store = SimpleNamespace(
        catalog=lambda: catalog, publication=lambda _: {"signature": "published"},
        block_payloads=lambda ids: [rows[key] for key in ids],
        source_segment_blocks=lambda doc_id, label: read(doc_id, label, ("0", "1", "2")),
        source_segment_narratives=lambda doc_id, label: read(doc_id, label, ("0", "3", "4")),
    )
    config = ServingConfig(
        verified_published_segment=True, verified_segment_attribution=True,
        presentation_reuse=True, segment_routing=True,
    )
    conversation = Conversation(id="test", owner_id="owner", default_as_of="2026-08-01", created_at="test")
    history = []
    for i, (message, reason, amount) in enumerate(
        [
            ("Nova Services FY2025 比上年多卖了多少？", SALES_REASON, "200 百万"),
            ("利润率也涨了吗？", MARGIN_REASON, "增加 5.00 个百分点"),
        ], 1,
    ):
        turn = new_turn(conversation, i, {"turn_id": f"turn-{i}", "message": message})
        prepared = prepare_research_turn(conversation, turn, history, presentation_reuse=True)
        trace = execute_with_presentation(prepared, turn, config, store, None, None)
        result = TurnResult.model_validate(trace["presentation_run_receipt"])
        assert result.outcome == "answered" and result.reason == reason and amount in result.answer
        assert not trace["generation"]["model_called"]
        history.append(turn.model_copy(update={"status": "completed", "result": result}))
    return conversation, history, config, store, rows, reads


def follow_up(segment, question):
    conversation, history, *_ = segment
    turn = new_turn(conversation, 3, {"turn_id": "turn-3", "message": question})
    prepared = prepare_research_turn(conversation, turn, history, presentation_reuse=True)
    return turn, prepared


def test_research_margin_attribution_from_a_published_segment(segment):
    _, _, config, store, _, reads = segment
    turn, prepared = follow_up(segment, "公司如何解释？可以把这 5 个点全部归给 Analytics 吗？")
    trace = execute_with_presentation(prepared, turn, config, store, None, None)
    result = TurnResult.model_validate(trace["presentation_run_receipt"])
    assert result.reason == REASON and not trace["generation"]["model_called"]
    assert result.source_turn_ids == ["turn-2"]
    assert [e["citation"] for e in trace["runtime_evidence"]] == ["E1", "E2", "E3", "E4"]
    assert "additional subscriptions" in result.answer and "increased distribution costs" in result.answer
    assert "storage subscriptions" in result.answer
    assert "没有量化 Analytics 单独贡献" in result.answer
    assert reads == [("0", "1", "2"), ("0", "3", "4")]


def test_narrower_product_margin_reports_the_source_boundary(segment):
    _, _, config, store, _, reads = segment
    turn, prepared = follow_up(segment, "这个能当成 Nova Services 的 Analytics 业务利润率吗？")
    trace = execute_with_presentation(prepared, turn, config, store, None, None)
    result = TurnResult.model_validate(trace["presentation_run_receipt"])
    assert result.outcome == "insufficient_evidence" and result.reason == BOUNDARY_REASON
    assert "存储" in result.answer and "Analytics" in result.answer and "[E1]" in result.answer
    assert reads == [("0", "1", "2")]


@pytest.mark.parametrize("reason", ["wrong_delta", "stale_snapshot", "another_year", "explicit_product", "wrong_issuer"])
def test_attribution_falls_back_when_request_or_public_disclosure_is_incompatible(segment, reason):
    _, _, _, store, rows, reads = segment
    number = 9 if reason == "wrong_delta" else 5
    _, prepared = follow_up(
        segment, f"How did management explain it? Can we attribute all {number} pp to Analytics?"
    )
    if reason == "stale_snapshot":
        prepared = replace(prepared, request=prepared.request.model_copy(update={"as_of": "2026-07-01"}))
    elif reason in {"another_year", "explicit_product", "wrong_issuer"}:
        row = rows["4"]["payload"]
        if reason == "another_year":
            row["text"] = row["text"].replace("2024", "2023")
        elif reason == "explicit_product":
            row["text"] = row["text"].replace("storage", "Analytics")
        else:
            row["document_id"] = "other"
    assert follow_attribution(prepared, store) is None
    if reason in {"wrong_delta", "stale_snapshot"}:
        assert reads == [("0", "1", "2")]
