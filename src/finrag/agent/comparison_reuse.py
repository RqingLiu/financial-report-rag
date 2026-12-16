"""Persist verified comparison scope and re-read a pinned, restated segment table."""

import re

from finrag.agent.comparison_memory import DIRECTIVE, requested_comparison
from finrag.agent.conversation_layers import baseline_candidates
from finrag.agent.group_scope import (
    AGGREGATE,
    AGGREGATE_ENGLISH,
    GROUP_COUNTS,
    SAME_SCOPE_CHANGE,
    named_parts,
)
from finrag.agent.presentation import rehydrate, rehydrate_citations
from finrag.agent.state import (
    ComparisonBasis,
    PresentationSnapshot,
    PresentationSpan,
    ResolvedIntent,
    TurnResult,
)
from finrag.answering.calculations import numeric
from finrag.answering.segment_margin import YEAR_HEADER, row_amounts
from finrag.answering.statement_lookup import SCALES, UNITS, column_date
from finrag.core.models import Block

PROFIT_GROUP = re.compile(r"operating (?:income(?: \(loss\))?|profit)", re.IGNORECASE)
OTHER_PROFIT_GROUP = re.compile(r"(?:gross profit|net (?:income|profit))(?: \(loss\))?", re.IGNORECASE)
GENERAL_PROFIT = re.compile(
    r"(?:这|那)(?P<count>[两二三四])块(?:业务)?(?:合起来|合在一起|合计)赚多少", re.IGNORECASE,
)
GENERAL_PROFIT_EN = re.compile(
    r"how much did (?:these|those|the) (?P<count>two|three|four) "
    r"(?:businesses|segments|divisions) earn (?:combined|together)",
    re.IGNORECASE,
)
INTRODUCTION = re.compile(r"^(?:我(?:现在|主要|更)?(?:想知道|想看|关心)|请(?:问|告诉我))\s*")
RECALL = re.compile(
    r"(?:回到(?:一开始|之前|先前|最初)(?:那|这)(?P<count>[两二三四])块(?:合着算|合起来算|合在一起算)的(?:经营)?利润[，,]\s*)?"
    r"比(?:刚才定的|之前确认的|已确认的|保存的|原来的)(?:基准|基线)(?:高|低|差)多少[？?。]?",
)
PRIOR_SEGMENTS_RESTATED = re.compile(
    r"\b(?:all\s+)?prior(?:[- ]period)?(?:\s+periods?)?\s+segment (?:amounts|data|results)"
    r"\s+(?:were|have been|was)\s+(?:retrospectively adjusted|restated|recast)\b", re.IGNORECASE,
)
METRIC = "分部经营利润"
TEMPORARY_AMOUNT = "verified_temporary_group_operating_income"
TEMPORARY_CHANGE = "verified_temporary_group_income_change"


def baseline_request(question):
    directive = requested_comparison(question)
    if not directive or directive[1] != "restated":
        return None
    anchor = DIRECTIVE.search(question)
    if question[anchor.end():].strip(" 。.！？!?"):
        return None
    prefix = INTRODUCTION.sub("", question[: anchor.start()].strip())
    match = (GENERAL_PROFIT.fullmatch(prefix) or GENERAL_PROFIT_EN.fullmatch(prefix)
             or AGGREGATE.fullmatch(prefix) or AGGREGATE_ENGLISH.fullmatch(prefix))
    metric = match.groupdict().get("metric") if match else None
    if not match or (metric and metric.casefold() not in {
        "经营利润", "营业利润", "operating income", "operating profit",
    }):
        return None
    return directive[0], GROUP_COUNTS.get((match["count"] or "").casefold())


def comparison_request(question):
    return bool(RECALL.fullmatch(question.strip()))


def temporary_group_request(question):
    raw = question.strip()
    if SAME_SCOPE_CHANGE.fullmatch(raw):
        return "change", None
    match = AGGREGATE.fullmatch(raw) or AGGREGATE_ENGLISH.fullmatch(raw)
    if match and match["metric"].casefold() in {"经营利润", "营业利润", "operating income", "operating profit"}:
        count = match["count"]
        return "amount", GROUP_COUNTS[count.casefold()] if count else None
    return None


def group_pattern(parts):
    return r"(?<!\w)" + r"\s*(?:and|&|\+)\s*".join(re.escape(p) for p in parts) + r"(?!\w)"


def is_restatement_note(text, parts):
    return bool(
        PRIOR_SEGMENTS_RESTATED.search(text)
        and not re.search(r"\b(?:except|excluding|exception)\b", text, re.IGNORECASE)
        and re.search(r"\b(?:combined|merged)\s+(?:the\s+)?" + group_pattern(parts) + r"\s+segments?\b", text, re.IGNORECASE)
    )


def operating_row(text, period_end, parts):
    rows = [line.split("|") for line in text.splitlines()]
    matches = [i for i, r in enumerate(rows) if YEAR_HEADER.search(" ".join(r))]
    if len(matches) != 1 or matches[0] + 2 >= len(rows):
        return None
    header = matches[0]
    dates = [column_date(p) for p in rows[header + 1] if p.strip()]
    current = column_date(period_end)
    if not current or len(dates) < 2 or None in dates or len(set(dates)) != len(dates) or max(dates) != current:
        return None
    prior = sorted(dates)[-2]
    if not 350 <= (current - prior).days <= 380:
        return None
    scale = UNITS.fullmatch(" ".join(p.strip() for p in rows[header + 2] if p.strip()))
    if not scale:
        return None
    group_headings = [i for i in range(header + 3, len(rows))
                      if PROFIT_GROUP.fullmatch(rows[i][0].strip().rstrip(":"))
                      and not any(p.strip() for p in rows[i][1:])]
    if len(group_headings) != 1:
        return None
    group = []
    for row in rows[group_headings[0] + 1 :]:
        if not row[0].strip() or not any(p.strip() for p in row[1:]):
            break
        group.append(row)
    named = [r for r in group if re.fullmatch(group_pattern(parts), r[0].strip(), re.IGNORECASE)]
    if len(named) != 1 or not (amounts := row_amounts(named[0], len(dates))):
        return None
    for i, heading in enumerate(rows[header + 3 :], header + 3):
        if not OTHER_PROFIT_GROUP.fullmatch(heading[0].strip().rstrip(":")) or any(p.strip() for p in heading[1:]):
            continue
        for row in rows[i + 1 :]:
            if not any(p.strip() for p in row[1:]):
                break
            if re.fullmatch(group_pattern(parts), row[0].strip(), re.IGNORECASE):
                return None
    explicit_usd = (scale[2] or "").casefold() in {"u.s. dollars", "usd"}
    if not explicit_usd and (scale[2] or not any(p.strip() == "$" for row in group for p in row[1:])):
        return None
    unit = SCALES[scale[1].lower()] + ("美元" if explicit_usd else "（原表以 $ 列示）")
    return numeric(amounts[dates.index(current)]), numeric(amounts[dates.index(prior)]), unit, "|".join(named[0])


def complete_blocks(item, blocks):
    return [b for s in item["source_spans"] if (b := blocks.get(s["block_id"]))
            and b.document_id == item["document_id"] and b.start == s["start"] and b.end == s["end"]
            and b.text in item["text"]]


def verified_group(store, evidence, pins, parts, ticker, year, *, look_up_note=False):
    catalog = store.catalog()
    ids = sorted({s["block_id"] for item in evidence.values() for s in item["source_spans"]})
    if not ids or len(ids) > 128:
        return None
    blocks = {r["payload"]["id"]: Block.model_validate(r["payload"]) for r in store.block_payloads(ids)}
    candidates = []
    for citation, item in evidence.items():
        doc = catalog.by_id.get(item["document_id"])
        if not doc or doc.ticker != ticker or doc.fiscal_year != year or doc.form not in {"10-K", "10-K/A"}:
            continue
        mapped = complete_blocks(item, blocks)
        for table in mapped:
            if table.kind != "table" or len(table.text) > 16000:
                continue
            try:
                values = operating_row(table.text, doc.period_end, parts)
            except (ArithmeticError, ValueError):
                continue
            if values is not None:
                candidates.append((doc, table, mapped, values, pins[citation]))
    if not candidates or len({x[3][:3] for x in candidates}) != 1:
        return None
    for doc, table, mapped, values, pin in candidates:
        if doc.form != "10-K":
            continue
        notes = (Block.model_validate(r["payload"]) for r in store.restatement_notes(doc.id)) if look_up_note else mapped
        note = next((b for b in notes if b.document_id == doc.id and b.kind == "text"
                    and is_restatement_note(b.text, parts)), None)
        if note:
            combined = pin.model_copy(update={"spans": [
                PresentationSpan(block_id=b.id, start=b.start, end=b.end) for b in (note, table)
            ]})
            return values, combined, doc
    return None


def comparable_answer(prepared, store, *, temporary_reuse=False):
    request, context, prior = prepared.request, prepared.planning_context, prepared.presentation_prior
    if context is None:
        return None
    base = baseline_request(request.question)
    temporary = temporary_group_request(request.question) if temporary_reuse else None
    saved = context.comparison if context.comparison_status == "available" else None
    if base or temporary:
        focus = context.latest_focus
        if not prior or not focus or context.latest_focus_turn_id != prior.id or len(focus.tickers) != 1:
            return None
        if len(focus.fact_years) != 1:
            return None
        year = focus.fact_years[0]
        base_year, count = base if base else (year - 1, temporary[1])
        if year != base_year + 1 or base_year < 1900:
            return None
        ticker = focus.tickers[0]
        parts, _ = named_parts(focus, context.recent_users, ticker)
        if not parts or (count and len(parts) != count):
            return None
        if temporary and (
            context.pending_clarification or context.comparison_status != "inactive"
            or (temporary[0] == "change" and (
                prior.result.reason != TEMPORARY_AMOUNT or focus.metric != METRIC
                or focus.business_scope != " + ".join(parts)
            ))
        ):
            return None
        source = prior.result.presentation
        pins = source.citations
        evidence = rehydrate(source, request, store) or {}
        evidence = {k: e for k, e in evidence.items() if e["document_id"] in context.prior_report_ids}
        source_turn = prior.id
    elif (recall := RECALL.fullmatch(request.question.strip())) and saved and saved.source_pin and saved.basis.metric == METRIC:
        basis = saved.basis
        registry = prepared.baseline_registry
        if registry is not None:
            alternatives = baseline_candidates(
                registry, ticker=basis.ticker, business_scope=basis.business_scope, metric=basis.metric,
            )
            if any(row.basis != basis or row.source_pin != saved.source_pin for row in alternatives):
                return None
        parts = tuple(basis.business_members) or tuple(basis.business_scope.split(" + "))
        base_year, ticker = basis.base_fiscal_year, basis.ticker
        year = base_year + 1
        focus = context.latest_focus
        count = GROUP_COUNTS.get(recall["count"])
        if (len(parts) < 2 or not focus or focus.tickers != [ticker] or focus.fact_years != [year]
            or (count and len(parts) != count) or (not count and focus.business_scope != basis.business_scope)
            or basis.presentation != "restated" or saved.source_pin.document_id != basis.source_document_id):
            return None
        pins = {"E1": saved.source_pin}
        evidence = rehydrate_citations(pins, request, store) or {}
        source_turn = saved.confirmed_in_turn_id
    else:
        return None
    verified = verified_group(
        store, evidence, pins, parts, ticker, year,
        look_up_note=bool(base or (temporary and temporary[0] == "amount")),
    )
    if not verified:
        return None
    (current, original, unit, row), pin, doc = verified
    evidence = rehydrate_citations({"E1": pin}, request, store)
    if not evidence:
        return None
    if base:
        text = f"按 {' 与 '.join(parts)} 合并分部的经营利润口径，FY{base_year} 重述基准为 **{original:,f} {unit}**[E1]。已保存这个分部范围、指标和基准财年。"
        basis = ComparisonBasis(ticker=ticker, metric=METRIC, business_scope=" + ".join(parts), business_members=list(parts),
                                base_fiscal_year=base_year, presentation="restated", source_document_id=doc.id, unit=unit)
        years, reason = [base_year], "verified_restated_group_baseline"
    elif temporary and temporary[0] == "amount":
        text = (
            f"{ticker} FY{year} 的 {' 与 '.join(parts)} 合并分部经营利润为 **{current:,f} {unit}**[E1]。"
            "该年报将这些业务合并列为一个报告分部[E1]。"
        )
        basis, years, reason = None, [year], TEMPORARY_AMOUNT
    else:
        change = current - original
        movement = "持平" if not change else f"{'高' if change > 0 else '低'} **{abs(change):,f} {unit}**"
        comparison = "重述列" if temporary else "重述基准"
        text = f"{' 与 '.join(parts)} 合并分部 FY{year} 经营利润比 FY{base_year} {comparison}{movement}（{current:,f} − {original:,f}）[E1]。"
        basis = None
        years, reason = [year, base_year], TEMPORARY_CHANGE if temporary else "verified_restated_group_difference"
    intent = ResolvedIntent(
        question=request.question, tickers=[ticker], metric=METRIC, business_scope=" + ".join(parts), business_members=list(parts),
        fact_years=years, unit=unit,
        history_source_turn_ids=[source_turn] if base or temporary else [],
        comparison_source_turn_id=None if base or temporary else source_turn,
    )
    result = TurnResult(
        outcome="answered", answer=text, route="reuse_evidence", resolved_question=request.question,
        resolved_intent=intent, comparison_definition=basis, source_turn_ids=[source_turn], report_document_ids=[doc.id],
        reason=reason,
        presentation=PresentationSnapshot(as_of=request.as_of, statements=[text], citations={"E1": pin}),
        citation_map={"E1": {"source_turn_id": source_turn, "document_id": doc.id}}, pending_action="clear",
    )
    return result, [{**evidence["E1"], "citation": "E1"}], row
