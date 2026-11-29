"""Source validity is mechanical; fixture relevance is not a semantic evaluation."""

from datetime import date

import pytest

from finrag.agent.conversation_evidence import (
    GapJob,
    merge_references,
    validate_gaps,
    validate_reference,
)
from finrag.agent.conversation_mock import FixtureSources
from finrag.agent.planner import ConfirmedContext


def setup_source():
    source = FixtureSources()
    ref = source.retrieve(2024, "turn1")
    return ref, source.read(ref), ConfirmedContext(ticker="DEMO", report_years=[2024])


@pytest.mark.parametrize(
    "field",
    [
        "document_id",
        "accession",
        "document_hash",
        "publication_id",
        "block_id",
        "report_fy",
        "filed_at",
    ],
)
def test_reused_reference_must_match_current_published_identity(field):
    ref, block, scope = setup_source()
    value = 2023 if field == "report_fy" else date(2024, 1, 1) if field == "filed_at" else "changed"
    bad = block.model_copy(update={field: value})
    result = validate_reference(ref, bad, scope, date(2026, 11, 16), relevant=True)
    assert not result["accepted"] and result["reason"] == field + "_mismatch"


def test_scope_date_span_quote_chunk_and_relevance_gates():
    ref, block, scope = setup_source()
    cutoff = date(2026, 11, 16)
    check = lambda r=ref, b=block, s=scope, c=cutoff, relevant=True: validate_reference(
        r, b, s, c, relevant=relevant
    )
    assert check()["accepted"]
    assert check(b=None)["reason"] == "source_or_publication_missing"
    assert check(c=date(2024, 1, 1))["reason"] == "after_cutoff"
    assert (
        check(s=ConfirmedContext(ticker="OTHER", report_years=[2024]))["reason"]
        == "company_out_of_scope"
    )
    assert (
        check(s=ConfirmedContext(ticker="DEMO", report_years=[2025]))["reason"]
        == "report_year_out_of_scope"
    )
    assert check(s=ConfirmedContext(excluded_tickers=["DEMO"]))["reason"] == "company_out_of_scope"
    assert check(r=ref.model_copy(update={"end": 100000}))["reason"] == "invalid_span"
    assert (
        check(b=block.model_copy(update={"text": block.text.replace("100", "999")}))["reason"]
        == "quote_hash_mismatch"
    )
    assert check(r=ref.model_copy(update={"quote_hash": None}))["reason"] == "quote_hash_mismatch"
    assert (
        check(r=ref.model_copy(update={"chunk_id": "missing"}))["reason"] == "chunk_span_mismatch"
    )
    assert check(relevant=False)["reason"] == "relevance_not_confirmed"


def test_gap_jobs_and_merge_share_a_bound_and_remap_citations():
    ref, block, scope = setup_source()
    job = GapJob(need_id="n", description="revenue", tickers=["DEMO"], report_years=[2024])
    assert validate_gaps([job], scope) == [job]
    with pytest.raises(ValueError, match="out_of_scope"):
        validate_gaps([job.model_copy(update={"report_years": [2025]})], scope)
    with pytest.raises(ValueError, match="budget"):
        validate_gaps([job, job], scope, max_jobs=1)
    other = FixtureSources().retrieve(2025, "turn2")
    refs, mapping = merge_references(
        [(ref, block.text, True), (ref, block.text, True), (other, "additional", False)],
        max_items=1,
    )
    assert len(refs) == 1 and refs[0].id == "E1" and mapping["E1"]["reused"]
    assert mapping["E1"]["source_turn_id"] == "turn1"
    assert merge_references([(ref, block.text, True)], max_characters=1) == ([], {})
