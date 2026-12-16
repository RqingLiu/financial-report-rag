import pytest
from test_planning import filing

from finrag.agent.conversation_planning import ConversationPlanningContext, PriorUserTurn
from finrag.agent.planner import Catalog
from finrag.answering.revenue_growth import verified_revenue_growth
from finrag.core.models import Block


def request(corrupt=None):
    reports = [
        filing(year=2024).model_copy(update={"period_end": "2024-06-30", "filed_at": "2024-08-08"}),
        filing(year=2025).model_copy(update={"period_end": "2025-06-29", "filed_at": "2025-08-08"}),
    ]
    first = (
        "| Year Ended\n | June 30, 2024 | July 2, 2023\n"
        "Revenue: | (In millions)\nCommercial | $ | 130 | $ | 100\nConsumer | $ | 22 | $ | 17"
    )
    heading = "Revenue by Product Category" if corrupt == "basis" else "Revenue by End Market"
    overlap = 131 if corrupt == "overlap" else 130
    second = (
        f"| Year Ended\n | June 29, 2025 | June 30, 2024\n{heading}: | (In millions)\n"
        f"Commercial | $ | 156 | $ | {overlap}\nConsumer | $ | 45 | $ | 22"
    )
    if corrupt == "zero":
        first = first.replace("130 | $ | 100", "130 | $ | 0")
    if corrupt == "units":
        second = second.replace("In millions", "In thousands")
    if corrupt == "date":
        second = second.replace("June 30, 2024", "July 1, 2024")
    tables = [
        (reports[0], "E1", first, "The following table summarizes revenue by end market:"),
        (reports[1], "E2", second, ""),
    ]
    rows, evidence = {}, []
    for filing_record, citation, text, caption in tables:
        blocks = []
        if caption:
            blocks.append(
                Block(
                    id=f"{citation}-caption",
                    document_id=filing_record.id,
                    ordinal=1,
                    section="Item 8",
                    kind="text",
                    text=caption,
                    start=0,
                    end=len(caption),
                    locator={},
                )
            )
        blocks.append(
            Block(
                id=f"{citation}-table",
                document_id=filing_record.id,
                ordinal=2,
                section="Item 8",
                kind="table",
                text=text,
                start=1000,
                end=1000 + len(text),
                locator={},
            )
        )
        rows.update({b.id: {"payload": b.model_dump()} for b in blocks})
        evidence.append(
            {
                "citation": citation,
                "document_id": filing_record.id,
                "text": "\n\n".join(b.text for b in blocks),
                "source_spans": [
                    {"block_id": b.id, "start": b.start, "end": b.end} for b in blocks
                ],
            }
        )
    focus = {
        "tickers": ["ACME"],
        "fact_years": [2024, 2025],
        "metric": "revenue",
        "business_scope": "Commercial",
        "question": "Give me the annual Commercial revenues.",
    }
    context = ConversationPlanningContext(latest_focus=focus, latest_focus_turn_id="prior")
    data = {
        "inputs": {"original_question": "Was revenue growth accelerating?"},
        "plan": {
            "as_of": "2026-01-01",
            "companies": [{"ticker": "ACME", "report_years": [2024, 2025]}],
            "needs": [
                {"id": "n1", "description": "Year-over-year growth"},
                {"id": "n2", "description": "Management's growth drivers"},
            ],
        },
        "conversation_resolution": {
            "intent": {
                **focus,
                "metric": "revenue growth rate",
                "history_source_turn_ids": ["prior"],
            },
        },
        "runtime_evidence": evidence,
    }
    return data, context, Catalog(reports), lambda ids: [rows[x] for x in ids]


def test_rates_use_same_table_pairs_and_only_answer_requested_direction():
    result = verified_revenue_growth(*request())
    assert result["answer"].startswith("Annual revenue growth slowed each year.")
    assert "30.00%" in result["answer"] and "20.00%" in result["answer"]
    assert "FY2023 comparison base was 100 [E1]" in result["answer"]
    assert result["structured_answer"]["omitted_needs"] == ["n2"]
    assert [row["citations"] for row in result["arithmetic_audit"]["results"]] == [["E1"], ["E2"]]


@pytest.mark.parametrize("phrase", ("Commercial revenue", "Commercial reportable segment revenue"))
def test_user_basis_controls_which_table_can_supply_growth(phrase):
    data, context, catalog, read = request()
    context.latest_focus.business_scope = "Commercial segment"
    context.latest_focus.metric = "Commercial revenue"
    context.recent_users = [PriorUserTurn(turn_id="prior", question=f"Show {phrase}.")]
    data["conversation_resolution"]["intent"].update(
        business_scope="Commercial business segment", metric="Commercial revenue",
    )
    result = verified_revenue_growth(data, context, catalog, read)
    if "reportable segment" in phrase:
        assert result is None
    else:
        assert "20.00%" in result["answer"]


@pytest.mark.parametrize("corrupt", ["overlap", "date", "basis", "zero", "units"])
def test_disagreeing_comparatives_or_missing_baseline_fall_back(corrupt):
    assert verified_revenue_growth(*request(corrupt)) is None


def test_compound_request_or_changed_history_do_not_read_tables():
    data, context, catalog, _ = request()

    def unexpected(_):
        pytest.fail("must leave this question to the ordinary workflow")

    data["inputs"]["original_question"] = "Was revenue growth accelerating, and why?"
    assert verified_revenue_growth(data, context, catalog, unexpected) is None
    data["inputs"]["original_question"] = "Was revenue growth accelerating?"
    context.latest_focus.business_scope = "Consumer"
    assert verified_revenue_growth(data, context, catalog, unexpected) is None


@pytest.mark.parametrize("language", ["English", "中文"])
def test_growth_projection_preserves_full_user_objective_after_pruning(language):
    data, context, catalog, read = request()
    q = "Was revenue growth accelerating?" if language == "English" else "同比增长率在加快吗？"
    data["inputs"]["original_question"] = q
    data["plan"]["needs"] = [{"id": "annual", "description": "Management's growth drivers", "source_quote": q}]
    data["conversation_resolution"]["intent"]["metric"] = "commercial revenue growth"
    result = verified_revenue_growth(data, context, catalog, read)
    assert "30.00%" in result["answer"] and "20.00%" in result["answer"]
    assert result["structured_answer"]["sections"][0]["need_id"] == "annual"
    assert result["structured_answer"]["omitted_needs"] == []
    for other in ("Industrial revenue growth", "Commercial margin growth", "Commercial revenue per user"):
        data["conversation_resolution"]["intent"]["metric"] = other
        assert verified_revenue_growth(data, context, catalog, read) is None
