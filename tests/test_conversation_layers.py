from datetime import date

import pytest

from finrag.agent.conversation_layers import (
    HistoryNeed,
    SummaryAnchor,
    SummaryReceipt,
    apply_baseline_mutation,
    baseline_candidates,
    clarification_options,
    registry_for,
    resolve_history,
    scope_key,
    select_baselines,
)
from finrag.agent.state import (
    BaselineMutation,
    ComparisonBasis,
    Conversation,
    ConversationTurn,
    EvidenceRef,
    PresentationCitation,
    ResolvedIntent,
    SavedBaseline,
    SavedComparison,
    TurnInput,
    TurnResult,
)


def turn(n, text, *, conversation="session"):
    return ConversationTurn(
        id=f"turn-{n}", conversation_id=conversation, sequence=n, started_at="2026-01-01",
        input=TurnInput(client_key=f"client-{n}", expected_revision=n - 1, raw_message=text),
        status="completed",
    )


def summary_anchor(record, *, supersedes=()):
    return SummaryAnchor(
        turn_id=record.id, topic="cost_basis", ticker="ABC", field="formula",
        excerpt=record.input.raw_message, supersedes=list(supersedes),
    )


@pytest.mark.parametrize("fault,reason", [
    ("stale", "summary_missing_or_stale"),
    ("omitted_correction", "possible_newer_correction"),
    ("foreign", "invalid_older_anchor"),
    ("conflict", "ambiguous_older_history"),
    ("forged", "invalid_older_anchor"),
    ("current_anchor", "invalid_older_anchor"),
])
def test_untrustworthy_old_memory_clarifies(fault, reason):
    old = turn(1, "Try formula A.")
    changed = turn(2, "Correction: use formula B.")
    recent = [turn(3, "Unrelated question"), turn(4, "A second unrelated question")]
    current = turn(5, "Use the formula we discussed earlier.")
    corrected = summary_anchor(changed, supersedes=[old.id])
    older = [old, changed]
    good = SummaryReceipt(through_sequence=2, anchors=[summary_anchor(old), corrected])
    receipts = {
        "stale": good.model_copy(update={"through_sequence": 1}),
        "omitted_correction": good.model_copy(update={"anchors": [summary_anchor(old)]}),
        "foreign": good,
        "conflict": good.model_copy(update={
            "anchors": [summary_anchor(old), summary_anchor(changed)],
        }),
        "forged": good.model_copy(update={"anchors": [
            summary_anchor(old), corrected.model_copy(update={"excerpt": "Use formula C."}),
        ]}),
        "current_anchor": good.model_copy(update={"anchors": [summary_anchor(current)]}),
    }
    if fault == "foreign":
        older[1] = changed.model_copy(update={"conversation_id": "other"})
    need = HistoryNeed(topic="cost_basis", ticker="ABC", field="formula")
    found = resolve_history(current, recent, need, summary=lambda _: receipts[fault], older=lambda _: older)
    assert (found.route, found.reason, found.excerpt) == ("clarify", reason, None)
    assert found.summary_checked


def test_summary_consulted_only_when_recent_and_current_scope_are_insufficient():
    old = turn(1, "Use formula A for this comparison.")
    recent = [turn(2, "First other topic"), turn(3, "Second other topic")]
    need = HistoryNeed(ticker="ABC", topic="cost_basis", field="formula")
    current = turn(4, "Use the original formula we used earlier.")
    events = []

    def summary(boundary):
        events.append(("summary", boundary))
        return SummaryReceipt(through_sequence=boundary, anchors=[summary_anchor(old)])

    def older(boundary):
        events.append(("older", boundary))
        return [old]

    assert resolve_history(current, recent, None, summary=summary, older=older).route == "window"
    recent_need = need.model_copy(update={"recent_anchor_id": recent[-1].id})
    assert resolve_history(current, recent, recent_need, summary=summary, older=older).anchor_id == recent[-1].id
    assert resolve_history(current, recent, need).route == "clarify"
    assert not events
    found = resolve_history(current, recent, need, summary=summary, older=older)
    assert (found.route, found.anchor_id, found.excerpt) == ("summary", old.id, old.input.raw_message)
    assert events == [("summary", 1), ("older", 2)]


def test_recent_anchor_cannot_skip_issuer_or_newer_correction():
    anchor = turn(2, "Use operating income.")
    correction = turn(3, "Correction: use operating cash flow.")
    current = turn(4, "Use the number from earlier.")
    need = HistoryNeed(ticker="ABC", topic="cost_basis", field="metric", recent_anchor_id=anchor.id)
    decision = resolve_history(current, [anchor, correction], need)
    assert (decision.route, decision.reason) == ("clarify", "possible_newer_correction")
    anchor.result = TurnResult(
        outcome="answered", resolved_intent=ResolvedIntent(question="Other issuer", tickers=["XYZ"]),
    )
    decision = resolve_history(current, [anchor, correction], need)
    assert decision.route == "clarify" and decision.anchor_id is None


@pytest.mark.parametrize("field", ["scope", "metric", "formula"])
def test_compact_correction_rehydrates_omitted_predecessor(field):
    old = turn(1, "Focus on domestic orders.")
    changed = turn(2, "Correction: I meant international orders.")
    current = turn(5, "Go back to the definition we discussed earlier.")
    recent = [turn(3, "Recent question"), turn(4, "Another question")]
    anchor = summary_anchor(changed, supersedes=[old.id]).model_copy(update={"field": field})
    receipt = SummaryReceipt(through_sequence=2, anchors=[anchor])
    need = HistoryNeed(ticker="ABC", topic="cost_basis", field="scope")

    decision = resolve_history(current, recent, need, summary=lambda _: receipt, older=lambda _: [old, changed])

    assert decision.route == "summary"
    assert decision.anchor_id == changed.id
    assert decision.excerpt == changed.input.raw_message


@pytest.mark.parametrize("fault,reason", [
    ("missing", "invalid_supersession"),
    ("foreign", "invalid_supersession"),
    ("other_issuer", "invalid_supersession"),
    ("other_anchor_issuer", "invalid_older_anchor"),
    ("other_topic", "no_matching_summary_anchor"),
    ("unrelated_field", "no_matching_summary_anchor"),
    ("unit", "no_matching_summary_anchor"),
])
def test_compact_correction_keeps_scope_and_provenance_checks(fault, reason):
    old = turn(1, "Report the consolidated amount.")
    changed = turn(2, "Correction: use the segment amount.")
    anchor = summary_anchor(changed, supersedes=[old.id]).model_copy(update={"field": "scope"})
    need = HistoryNeed(ticker="ABC", topic="cost_basis", field="formula")
    if fault == "foreign":
        old.conversation_id = "other"
    if fault == "other_issuer":
        old.result = TurnResult(
            outcome="answered", resolved_intent=ResolvedIntent(question="Other issuer", tickers=["XYZ"]),
        )
    if fault == "other_anchor_issuer":
        changed.result = TurnResult(
            outcome="answered", resolved_intent=ResolvedIntent(question="Other issuer", tickers=["XYZ"]),
        )
    if fault == "other_topic":
        anchor.topic = "separate_comparison"
    if fault == "unrelated_field":
        anchor.field = "metric"
    if fault == "unit":
        need.field = "unit"
    receipt = SummaryReceipt(through_sequence=2, anchors=[anchor])
    current = turn(5, "Use the earlier definition.")
    recent = [turn(3, "Recent question"), turn(4, "Another question")]
    history = [changed] if fault == "missing" else [old, changed]
    decision = resolve_history(current, recent, need, summary=lambda _: receipt, older=lambda _: history)
    assert (decision.route, decision.reason, decision.excerpt) == ("clarify", reason, None)


def evidence_for(year):
    return EvidenceRef(
        id="E1", source_turn_id="turn-3", document_id="doc", accession="accession",
        document_hash="1" * 64, publication_id="published-v1", filed_at=date(2025, 3, 1),
        block_id="block", chunk_id="chunk", start=10, end=20, report_fy=2025,
        actual_period=f"FY{year}", unit="USD million", currency="USD", basis="reported",
        validation_version="checked",
    )


def baseline(year, ident, name=None):
    ref = evidence_for(year)
    return SavedBaseline(
        id=ident, name=name, confirmed_in_turn_id="turn-3", currency="USD",
        basis=ComparisonBasis(
            ticker="ABC", metric="revenue", business_scope="consolidated",
            base_fiscal_year=year, presentation="reported", source_document_id="doc",
            unit="USD million",
        ),
        source_pin=PresentationCitation(
            document_id="doc", document_hash=ref.document_hash, publication_id=ref.publication_id,
            chunk_id="chunk", spans=[{"block_id": "block", "start": 10, "end": 20}],
        ),
    )


def test_replace_scope_default_preserves_predecessor_and_clearing_does_not_revive_it():
    conversation = Conversation(
        id="session", owner_id="owner", created_at="2026-01-01", default_as_of=date(2026, 1, 1),
    )
    original, new = baseline(2023, "older", "older"), baseline(2024, "newer", "newer")
    registry = registry_for(conversation)
    registry.entries[original.id] = original
    scope = scope_key(original.basis, original.currency)
    registry.defaults[scope] = original.id
    conversation.baseline_registry = registry
    compare = turn(3, "以后改用 FY24 做默认。")
    patch = BaselineMutation(
        action="replace_default", authorization=compare.input.raw_message, entry=new, target_id=original.id,
    )
    result = TurnResult(
        outcome="answered", layered_memory=True, baseline_mutation=patch, evidence=[evidence_for(2024)],
    )
    replacement = apply_baseline_mutation(conversation, compare, result)
    assert replacement.defaults[scope] == new.id
    assert replacement.entries[original.id].superseded_by == new.id
    assert select_baselines(replacement, baseline_candidates(replacement), selected_ids=[original.id])[1][0].id == original.id
    conversation.baseline_registry = replacement
    clear = turn(4, "删除 newer 基准。")
    receipt = TurnResult(outcome="answered", layered_memory=True, baseline_mutation=BaselineMutation(
        action="clear", authorization=clear.input.raw_message, target_id=new.id,
    ))
    remaining = apply_baseline_mutation(conversation, clear, receipt)
    assert select_baselines(remaining, baseline_candidates(remaining)) == ("missing_baseline", [])
    assert original.id in remaining.entries


def test_old_singleton_migrates_only_for_opt_in_and_invalid_source_cannot_save():
    original = baseline(2023, "older")
    conversation = Conversation(
        id="session", owner_id="owner", created_at="2026-01-01", default_as_of=date(2026, 1, 1),
        comparison_baseline=SavedComparison(
            basis=original.basis, confirmed_in_turn_id=original.confirmed_in_turn_id,
            source_pin=original.source_pin,
        ),
    )
    t = turn(3, "把 FY24 保存为新版。")
    plain = TurnResult(outcome="answered")
    assert apply_baseline_mutation(conversation, t, plain) is None
    assert len(apply_baseline_mutation(conversation, t, plain.model_copy(update={"layered_memory": True})).entries) == 1
    claim = TurnResult(outcome="answered", layered_memory=True, baseline_mutation=BaselineMutation(
        action="save", entry=baseline(2024, "new", "新版"), authorization=t.input.raw_message,
    ), evidence=[evidence_for(2023)])
    with pytest.raises(ValueError, match="unverified_baseline_mutation"):
        apply_baseline_mutation(conversation, t, claim)
    assert apply_baseline_mutation(conversation, t, claim, interrupted=True) is None
    temporary = turn(3, "本轮用 FY24 做比较，默认设定仍保持。")
    update = claim.model_copy(update={
        "baseline_mutation": claim.baseline_mutation.model_copy(update={
            "action": "save_default", "authorization": temporary.input.raw_message,
        }),
        "evidence": [evidence_for(2024)],
    })
    with pytest.raises(ValueError, match="unconfirmed_baseline_mutation"):
        apply_baseline_mutation(conversation, temporary, update)


def test_same_name_across_scopes_has_distinct_clarification_choices():
    a, b = baseline(2023, "abc", "base"), baseline(2024, "xyz", "base")
    b.basis = b.basis.model_copy(update={"ticker": "XYZ"})
    c = Conversation(id="session", owner_id="owner", created_at="2026-01-01", default_as_of=date(2026, 1, 1))
    registry = registry_for(c)
    registry.entries.update({a.id: a, b.id: b})
    status, matches = select_baselines(registry, baseline_candidates(registry), names=["base"])
    assert status == "ambiguous_baseline"
    options = clarification_options(matches)
    assert len(options) == 2 and set(options.values()) == {"abc", "xyz"}
    assert select_baselines(registry, baseline_candidates(registry, ticker="XYZ"), names=["base"])[1] == [b]
