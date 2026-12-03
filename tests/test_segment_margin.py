from copy import deepcopy

import pytest

from finrag.answering.segment_margin import verified_segment_margin
from finrag.core.models import Block


def example(table=None):
    text = table or (
        "| Year Ended December 31,\n | 2024 | 2025 |\n"
        "Networks | | |\nNet sales | $ | 200 | $ | 400\n"
        "Operating expenses | 150 | 320\nOperating income | $ | 50 | $ | 80\n"
        "Consolidated | | |\nNet sales | 800 | 1500\nOperating income | 40 | 190"
    )
    block = Block(
        id="table",
        document_id="doc",
        ordinal=3,
        kind="table",
        section="Item 8",
        text=text,
        start=10,
        end=10 + len(text),
        locator={},
    )
    data = {
        "segment_margin_reference": "Networks",
        "plan": {"needs": [{"id": "n1"}], "as_of": "2026-06-01"},
        "conversation_resolution": {"intent": {"fact_years": [2025, 2024], "tickers": ["NEWCO"]}},
        "runtime_evidence": [
            {
                "citation": "E1",
                "ticker": "NEWCO",
                "fiscal_year": 2025,
                "filed_at": "2026-02-01",
                "document_id": "doc",
                "text": text,
                "source_spans": [{"block_id": block.id, "start": block.start, "end": block.end}],
            }
        ],
    }
    return data, block


def test_segment_margin_math_does_not_follow_the_question_direction():
    data, block = example()
    answer = verified_segment_margin(data, lambda _: [{"payload": block.model_dump()}])
    assert not answer["model_called"]
    assert answer["answer"].startswith("下降。")
    assert all(x in answer["answer"] for x in ("25.00%", "20.00%", "5.00 个百分点", "[E1]"))
    assert not answer["arithmetic_audit"]["rejected"]


@pytest.mark.parametrize("duplicate", [False, True])
def test_segment_rows_under_two_metric_headings(duplicate):
    text = (
        "| Year Ended December 31,\n | 2023 | 2024 | 2025\n"
        "Revenues: | | |\nNetworks | 50 | 200 | 400\nOther | 900 | 800 | 1100\n"
        "Operating income (loss): | | |\nNetworks | (5) | 50 | 80\nOther | 20 | 100 | 200"
    )
    if duplicate:
        text += "\nNetworks | 8 | 40 | 80"
    data, block = example(text)
    calculated = verified_segment_margin(data, lambda _: [{"payload": block.model_dump()}])
    if duplicate:
        assert calculated is None
    else:
        assert "减少 5.00 个百分点[E1]" in calculated["answer"]


@pytest.mark.parametrize(
    "kind", ["late", "partial", "missing_sales", "different_basis", "conflict"]
)
def test_segment_margin_declines_ambiguous_or_incomplete_source(kind):
    data, block = example()
    evidence = data["runtime_evidence"][0]
    records = [{"payload": block.model_dump()}]
    if kind == "late":
        evidence["filed_at"] = "2026-07-01"
    elif kind == "partial":
        evidence["source_spans"][0]["end"] -= 1
    elif kind in {"missing_sales", "different_basis"}:
        replacement = "Gross profit | 12 | 24" if kind == "different_basis" else "Net sales | 0 | 0"
        data, block = example(block.text.replace("Net sales | $ | 200 | $ | 400", replacement))
        records = [{"payload": block.model_dump()}]
    else:
        second = deepcopy(evidence)
        second.update(citation="E2", text=block.text.replace("50 | $ | 80", "50 | $ | 81"))
        other = block.model_copy(update={"id": "conflicting", "text": second["text"]})
        second["source_spans"][0]["block_id"] = other.id
        records.append({"payload": other.model_dump()})
        data["runtime_evidence"].append(second)
    assert verified_segment_margin(data, lambda _: records) is None
