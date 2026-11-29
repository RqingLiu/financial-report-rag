"""Offline replay behavior against pinned local filing spans."""

import socket

import pytest

from finrag.core.config import ROOT
from finrag.evaluation.conversation_replay import fault_probes, replay, summarize


@pytest.mark.corpus
def test_fixed_financial_replay_preserves_sources_and_attributes_old_scope(monkeypatch):
    if not (ROOT / "data/generalization/processed/GOOGL_FY2025.blocks.jsonl").is_file():
        pytest.skip("Prepared generalization corpus is required for the 49-turn replay")

    def forbid_network(*_args, **_kwargs):
        pytest.fail("Fixed-prefix replay attempted network access")

    monkeypatch.setattr(socket.socket, "connect", forbid_network)
    monkeypatch.setattr(socket.socket, "connect_ex", forbid_network)
    rows, identity, corpus = replay()
    summary = summarize(rows, fault_probes(corpus))
    assert (summary["turns"], summary["dialogues"]) == (49, 13)
    assert identity["provider_calls"] == 0
    assert all(probe["passed"] for probe in summary["fault_probes"].values())
    stress = summary["S01_T13"]
    for arm, origin in [
        ("H1", "persisted_confirmed_state"),
        ("H2", "persisted_confirmed_state"),
        ("H0_masked", "full_history"),
        ("H2_masked", "summary_receipt"),
    ]:
        recovery = stress[arm]["recovery"]
        assert recovery["origin"] == origin
        assert recovery["anchor"] == "S01.T02"
        assert recovery["delta_usd_million"] == "1668"
    assert stress["H1_masked"]["recent_ids"] == ["S01.T11", "S01.T12"]
    assert stress["H1_masked"]["status"] == "fail"
    assert stress["H1_masked"]["recovery"]["origin"] is None

    by_id = {row["turn_id"]: row for row in rows}
    cutoff = by_id["D05.T03"]["retrieval"]["R2"]
    assert cutoff["route"] == "filing_metadata" and not cutoff["delivered"]
    assert cutoff["metadata"][0]["body_eligible"] is False
    assert set(cutoff["rejected_old"].values()) == {"after_cutoff"}
    cross_company = by_id["D03.T02"]["retrieval"]
    assert cross_company["R2"]["reused"] == ["AMD25.721"]
    assert cross_company["R2"]["new_span_targets"] == ["NVDA26.1076"]
    assert cross_company["R2"]["report_target_probes"][0]["tickers"] == ["NVDA"]
    assert cross_company["R0"]["delivered"] == cross_company["R2"]["delivered"]
    for tid in ("S01.T07", "S01.T12"):
        q2 = by_id[tid]["rewrite"]["Q2"]
        assert q2["status"] == "pass" and q2["trigger_reasons"] == ["omitted_issuer"]
        assert q2["issuer_omission"]["source_turn_id"] == "S01.T01"
        assert q2["issuer_omission"]["candidates"] == ("AMD",)
    assert by_id["S01.T02"]["comparison_state_before"] is None
    written = by_id["S01.T02"]["comparison_state_after"]
    assert written["confirmed_in_turn_id"] == "S01.T02"
    assert (
        by_id["S01.T12"]["comparison_state_before"]
        == by_id["S01.T12"]["comparison_state_after"]
        == written
    )
    assert by_id["S01.T13"]["comparison_state_before"] == written
    assert by_id["D01.T02"]["comparison_state_before"] is None
    assert by_id["S01.T13"]["rewrite"]["Q2"]["receipt_source_turn_ids"] == ["S01.T02", "S01.T12"]
