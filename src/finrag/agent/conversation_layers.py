"""Opt-in state and source-anchored older-history resolution for conversations."""

import json
import re
import unicodedata
from collections.abc import Callable
from typing import Literal

from pydantic import Field, ValidationError

from finrag.agent.planner import Contract
from finrag.agent.scope import explicit_fiscal_years
from finrag.agent.state import BaselineRegistry, Outcome, SavedBaseline
from finrag.core.files import digest


def key(text):
    return " ".join(unicodedata.normalize("NFKC", text or "").casefold().split())


def scope_key(basis, currency):
    fields = (basis.ticker, basis.business_scope, basis.metric, basis.unit, currency)
    return json.dumps([key(f) for f in fields], ensure_ascii=False, separators=(",", ":"))


def registry_for(conversation):
    if conversation.baseline_registry is not None:
        return conversation.baseline_registry
    old = conversation.comparison_baseline
    if old is None:
        return BaselineRegistry()
    ident = "legacy-" + digest(old.model_dump_json())[:24]
    entry = SavedBaseline(id=ident, **old.model_dump())
    return BaselineRegistry(
        entries={ident: entry}, defaults={scope_key(old.basis, None): ident}
    )


def baseline_candidates(registry, *, ticker=None, business_scope=None, metric=None, unit=None, currency=None):
    filters = (ticker, business_scope, metric, unit, currency)
    return [
        e for e in registry.entries.values()
        if all(
            not requested or key(requested) == key(actual)
            for requested, actual in zip(
                filters, (e.basis.ticker, e.basis.business_scope, e.basis.metric, e.basis.unit, e.currency),
                strict=True,
            )
        )
    ]


def select_baselines(registry, candidates, *, names=(), selected_ids=(), allowed_ids=None):
    """A name has priority. Unnamed references use a compatible scoped default."""
    if allowed_ids is not None:
        candidates = [e for e in candidates if e.id in allowed_ids]
    if selected_ids:
        matching = {e.id: e for e in candidates}
        if any(ident not in matching for ident in selected_ids):
            return "missing_baseline", []
        return "baseline_selected", [matching[ident] for ident in dict.fromkeys(selected_ids)]
    if names:
        named = [[e for e in candidates if e.name and key(e.name) == key(name)] for name in names]
        if any(len(matches) != 1 for matches in named):
            return ("ambiguous_baseline" if any(len(matches) > 1 for matches in named)
                    else "missing_baseline"), candidates
        picked = {matches[0].id: matches[0] for matches in named}
        return "baseline_selected", list(picked.values())
    candidates = [e for e in candidates if e.superseded_by is None]
    if len(candidates) <= 1:
        return ("baseline_selected" if candidates else "missing_baseline"), candidates
    scopes = {scope_key(e.basis, e.currency) for e in candidates}
    if len(scopes) == 1:
        default = registry.defaults.get(next(iter(scopes)))
        if found := next((e for e in candidates if e.id == default), None):
            return "baseline_selected", [found]
    return "ambiguous_baseline", candidates


def clarification_options(candidates):
    if len(candidates) > 16:
        return {}
    short = [e.name or f"FY{e.basis.base_fiscal_year}" for e in candidates]
    options = {}
    for entry, name in zip(candidates, short, strict=True):
        if short.count(name) > 1:
            basis = entry.basis
            name = f"{name} · {basis.ticker} · {basis.business_scope} · {basis.metric} · FY{basis.base_fiscal_year} · {basis.presentation}"
        if name in options:
            name = f"{name} · {entry.id}"
        options[name] = entry.id
    return options


SAVE = re.compile(r"存|保留|留一|记为|保存|\b(?:save|keep|store|pin)\b", re.IGNORECASE)
DEFAULT = re.compile(r"默认|以后|今后|后面都|从现在起|\b(?:default|from now on|going forward)\b", re.IGNORECASE)
REPLACE = re.compile(r"改用|替换|换成|改成|更新|\b(?:replace|change|switch)\b", re.IGNORECASE)
CLEAR = re.compile(r"删除|清除|取消.{0,12}(?:基准|默认)|\b(?:clear|remove|delete)\b", re.IGNORECASE)
HYPOTHETICAL = re.compile(r"假设|要不要|可不可以|能不能|我想试|能否|\b(?:what if|could we|should we)\b", re.IGNORECASE)
NEGATED = re.compile(r"(?:别|不要|不用|先别|不必|do not|don't)\s*.{0,5}(?:保存|存成|存为|改用|替换|清除|设.{0,4}默认|save|replace|clear)", re.IGNORECASE)
ONE_TIME = re.compile(r"这次|本轮|仅一次|\b(?:just this once|only this time|for this turn)\b", re.IGNORECASE)


def authorized_write(mutation, raw):
    quote = mutation.authorization
    if quote not in raw or HYPOTHETICAL.search(raw) or ONE_TIME.search(quote):
        return False
    # A named save may expressly say to leave the default unset.
    if mutation.action != "save" and NEGATED.search(raw):
        return False
    if mutation.action == "save":
        return bool(SAVE.search(quote) and mutation.entry.name and mutation.entry.name in raw
                    and not re.search(r"(?:别|不要|不用)\s*(?:存|保留|记)|\b(?:do not|don't)\s+save", raw, re.IGNORECASE))
    if mutation.action == "save_default":
        return bool(DEFAULT.search(quote) and not REPLACE.search(quote)
                    and (SAVE.search(quote) or re.search(r"用.{0,28}(?:基准|基线)|\buse\b", quote)))
    if mutation.action == "replace_default":
        return bool(DEFAULT.search(quote) and REPLACE.search(quote))
    return bool(CLEAR.search(quote))


def verified_pin(entry, result, cutoff):
    pin = entry.source_pin
    if pin is None or entry.basis.source_document_id != pin.document_id:
        return False
    eligible = [
        ref for ref in result.evidence
        if (ref.document_id, ref.document_hash, ref.publication_id)
        == (pin.document_id, pin.document_hash, pin.publication_id)
        and ref.filed_at <= cutoff and ref.validation_version != "unvalidated"
        and ref.actual_period == f"FY{entry.basis.base_fiscal_year}"
        and key(ref.unit) == key(entry.basis.unit) and key(ref.currency) == key(entry.currency)
        and ref.basis == entry.basis.presentation
    ]
    return all(
        any(ref.block_id == span.block_id and ref.start <= span.start < span.end <= ref.end for ref in eligible)
        for span in pin.spans
    )


def apply_baseline_mutation(conversation, turn, result, *, interrupted=False):
    """Run within the existing terminal commit; proposal objects never arrive from HTTP."""
    mutation = result.baseline_mutation
    if mutation is not None and not result.layered_memory:
        raise ValueError("layered_memory_not_enabled")
    if not result.layered_memory or interrupted or result.error_code:
        return conversation.baseline_registry
    if mutation is None:
        return registry_for(conversation)
    if result.outcome not in {Outcome.ANSWERED, Outcome.PARTIAL}:
        raise ValueError("non_answer_baseline_mutation")
    if not authorized_write(mutation, turn.input.raw_message):
        raise ValueError("unconfirmed_baseline_mutation")
    current = registry_for(conversation)
    entries, defaults = current.entries.copy(), current.defaults.copy()
    target = entries.get(mutation.target_id)
    if mutation.action == "clear":
        if target is None or target.name is None or target.name not in mutation.authorization:
            raise ValueError("unconfirmed_baseline_clear_target")
        entries.pop(target.id)
        return BaselineRegistry(entries=entries, defaults={k: v for k, v in defaults.items() if v != target.id})
    entry = mutation.entry
    basis = entry.basis
    effective = turn.input.scope_patch.apply(conversation.scope)
    cutoff = result.disclosure_as_of or effective.as_of or conversation.default_as_of
    allowed = {c.ticker for c in effective.companies or []}
    if effective.ticker:
        allowed.add(effective.ticker)
    year_anchor = mutation.year_anchor or mutation.authorization
    if (
        entry.confirmed_in_turn_id != turn.id or entry.id in entries
        or year_anchor not in mutation.authorization
        or explicit_fiscal_years(year_anchor) != {basis.base_fiscal_year}
        or basis.ticker in effective.excluded_tickers or (allowed and basis.ticker not in allowed)
        or (effective.report_document_id and basis.source_document_id != effective.report_document_id)
        or not verified_pin(entry, result, cutoff)
    ):
        raise ValueError("unverified_baseline_mutation")
    scope = scope_key(basis, entry.currency)
    if entry.name and any(
        scope_key(e.basis, e.currency) == scope and key(e.name) == key(entry.name)
        for e in entries.values()
    ):
        raise ValueError("duplicate_baseline_name")
    if mutation.action == "replace_default" and (
        target is None or defaults.get(scope) != target.id
    ):
        raise ValueError("baseline_replacement_target_conflict")
    if mutation.action == "save_default" and scope in defaults:
        raise ValueError("explicit_baseline_replacement_required")
    entries[entry.id] = entry
    if mutation.action == "replace_default":
        entries[target.id] = target.model_copy(update={"superseded_by": entry.id})
    if mutation.action in {"save_default", "replace_default"}:
        defaults[scope] = entry.id
    return BaselineRegistry(entries=entries, defaults=defaults)


OLD_REFERENCE = re.compile(
    r"开头|一开始|最早|先前|之前|前面|上次|(?:回到|提到).{0,16}(?:纠正|试过|讨论|说过)"
    r"|\b(?:at the start|at the beginning|earlier|initially|originally|previously|go back)\b", re.IGNORECASE
)
CORRECTION = re.compile(r"纠正|说错|选错|更正|改口|\b(?:correction|actually|I meant|was wrong)\b", re.IGNORECASE)
WINDOW = 2


class HistoryNeed(Contract):
    """A typed requirement from the intent adapter; not a new user confirmation."""

    field: Literal["metric", "formula", "scope", "unit", "exclusion"]
    topic: str = Field(min_length=1, max_length=100)
    ticker: str
    recent_anchor_id: str | None = None


class SummaryAnchor(Contract):
    turn_id: str
    topic: str = Field(min_length=1, max_length=100)
    ticker: str
    field: Literal["metric", "formula", "scope", "unit", "exclusion"]
    excerpt: str = Field(min_length=1, max_length=1000)
    supersedes: list[str] = Field(default_factory=list, max_length=10)


class SummaryReceipt(Contract):
    through_sequence: int = Field(ge=0)
    anchors: list[SummaryAnchor] = Field(max_length=20)


class HistoryDecision(Contract):
    route: Literal["window", "summary", "clarify"]
    reason: str
    anchor_id: str | None = None
    excerpt: str | None = None
    summary_checked: bool = False


def bound_recent_context(context, *, budget=2000):
    """Retain the two most recent original messages only when they fit."""
    from finrag.ingestion.chunk import token_count

    messages = list(context.recent_users)
    for dropped in range(len(messages) + 1):
        kept = messages[dropped:]
        changes = {"recent_users": kept}
        if context.latest_focus_turn_id not in {entry.turn_id for entry in kept}:
            changes.update(latest_focus=None, latest_focus_turn_id=None, prior_report_ids=[])
        projection = context.model_copy(update=changes)
        size = token_count(projection.model_dump_json(exclude_none=True))
        if size <= budget:
            return projection, size
    raise ValueError("structured_memory_budget_exceeded")


def compatible(anchor, need):
    if (key(anchor.ticker), key(anchor.topic)) != (key(need.ticker), key(need.topic)):
        return False
    if anchor.field == need.field:
        return True
    # Scope is a broad label for older user definitions. The returned text is
    # reinterpreted by the caller; it does not establish an operand or a metric.
    return {anchor.field, need.field} in ({"scope", "metric"}, {"scope", "formula"})


def another_issuer(record, ticker):
    intent = record.result.resolved_intent if record.result else None
    return bool(intent and intent.tickers and key(ticker) not in map(key, intent.tickers))


def later_correction(record, *, after, turn, ticker):
    return (
        record.conversation_id == turn.conversation_id and record.eligible_for_context
        and after < record.sequence < turn.sequence
        and CORRECTION.search(record.input.raw_message) is not None
        and not another_issuer(record, ticker)
    )


def resolve_history(
    turn, recent, need, *, summary: Callable | None = None, older: Callable | None = None,
    available_summary_tokens=600, verified_reference=False,
):
    """Consult old history only for an unresolved reference to a prior discussion."""
    if need is None:
        return HistoryDecision(route="window", reason="no_older_history_needed")
    recent_anchor = next((t for t in recent if (
        t.id == need.recent_anchor_id and t.conversation_id == turn.conversation_id
        and t.eligible_for_context and t.sequence < turn.sequence and not another_issuer(t, need.ticker)
    )), None)
    if recent_anchor:
        if any(later_correction(t, after=recent_anchor.sequence, turn=turn, ticker=need.ticker) for t in recent):
            return HistoryDecision(route="clarify", reason="possible_newer_correction")
        return HistoryDecision(route="window", reason="recent_anchor_available", anchor_id=need.recent_anchor_id)
    if not verified_reference and not OLD_REFERENCE.search(turn.input.raw_message):
        return HistoryDecision(route="clarify", reason="missing_scope_without_old_reference")
    if summary is None or older is None or len(recent) < WINDOW or available_summary_tokens <= 0:
        return HistoryDecision(route="clarify", reason="no_eligible_older_memory")
    boundary = min(t.sequence for t in recent)
    if boundary <= 1:
        return HistoryDecision(route="clarify", reason="no_evicted_turns")
    result = {"route": "clarify", "summary_checked": True}
    try:
        receipt = summary(boundary - 1)
    except (OSError, LookupError, ValidationError):
        return HistoryDecision(**result, reason="summary_unavailable")
    if receipt is None or receipt.through_sequence != boundary - 1:
        return HistoryDecision(**result, reason="summary_missing_or_stale")
    anchors = [a for a in receipt.anchors if compatible(a, need)]
    if not anchors:
        return HistoryDecision(**result, reason="no_matching_summary_anchor")
    try:
        history = list(older(boundary))
    except (OSError, LookupError):
        return HistoryDecision(**result, reason="older_history_unavailable")
    by_id = {
        t.id: t for t in history
        if t.conversation_id == turn.conversation_id and t.eligible_for_context and t.sequence < boundary
    }
    accepted = {}
    for a in anchors:
        original = by_id.get(a.turn_id)
        if (
            original is None or a.excerpt not in original.input.raw_message
            or a.turn_id in accepted or another_issuer(original, need.ticker)
        ):
            return HistoryDecision(**result, reason="invalid_older_anchor")
        accepted[a.turn_id] = a
    replaced = set()
    for anchor in anchors:
        if anchor.supersedes and not CORRECTION.search(by_id[anchor.turn_id].input.raw_message):
            return HistoryDecision(**result, reason="unverified_summary_correction")
        for old in anchor.supersedes:
            original = by_id.get(old)
            if original is None or original.sequence >= by_id[anchor.turn_id].sequence:
                return HistoryDecision(**result, reason="invalid_supersession")
            if another_issuer(original, need.ticker):
                return HistoryDecision(**result, reason="invalid_supersession")
            # The compact receipt may retain only the newer anchor. Check the
            # predecessor against archived user-turn metadata, never surface it.
            replaced.add(old)
    survivors = [a for a in anchors if a.turn_id not in replaced]
    if len(survivors) != 1:
        return HistoryDecision(**result, reason="ambiguous_older_history")
    selected = survivors[0]
    if any(later_correction(t, after=by_id[selected.turn_id].sequence, turn=turn, ticker=need.ticker)
           for t in [*by_id.values(), *recent]):
        return HistoryDecision(**result, reason="possible_newer_correction")
    from finrag.ingestion.chunk import token_count

    encoded = json.dumps({"anchor_id": selected.turn_id, "excerpt": selected.excerpt}, ensure_ascii=False)
    if token_count(encoded) > available_summary_tokens:
        return HistoryDecision(**result, reason="summary_budget_exceeded")
    return HistoryDecision(
        route="summary", reason="old_user_anchor_verified", anchor_id=selected.turn_id,
        excerpt=selected.excerpt, summary_checked=True,
    )
