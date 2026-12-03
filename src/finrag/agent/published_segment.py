"""Verify a published segment's sales, operating margin and scope."""

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, DecimalException

from finrag.agent.presentation import rehydrate, rehydrate_citations
from finrag.agent.segment_followup import MARGIN_FOLLOWUP, propose_segment_margin
from finrag.agent.state import (
    PresentationCitation,
    PresentationSnapshot,
    PresentationSpan,
    ResolvedIntent,
    TurnResult,
)
from finrag.answering.calculations import Worksheet, execute_worksheet, numeric
from finrag.answering.segment_margin import (
    metric_group_operands,
    table_operands,
    verified_segment_margin,
)
from finrag.answering.statement_lookup import SCALES
from finrag.core.models import Block

INITIAL = re.compile(
    r"(?P<label>[A-Za-z][A-Za-z0-9 .&-]{0,59}?)\s+(?:FY\s*)?(?P<year>20\d{2})\s*(?:财年)?"
    r"(?:与|较|比)(?:上一年|上年|前一年)(?:多卖了多少|少卖了多少|的销售额变了多少|的营收变了多少)[？?。]?",
    re.IGNORECASE,
)
SUBSCOPE = re.compile(
    r"(?:这|那)(?:个|项|一项)?(?:能|可以)(?:直接)?(?:当成|当作|视为|算作)\s*"
    r"(?P<label>[A-Za-z][A-Za-z0-9 .&-]{0,59}?)\s*的\s*(?P<category>[A-Za-z0-9][A-Za-z0-9 -]{0,27}?)"
    r"\s*(?:业务|产品线|产品)(?:的)?(?:经营)?利润率(?:吗)?[？?。]?",
    re.IGNORECASE,
)
CAPTION_SCALE = re.compile(
    r"\(in (thousands|millions|billions)(?: of (u\.s\. dollars|usd))?\)", re.IGNORECASE
)
SALES_REASON = "verified_published_segment_sales"
MARGIN_REASON = "verified_published_segment_margin"
BOUNDARY_REASON = "published_segment_is_broader_than_product"
VERSION = "verified-published-segment-v1"


def segment_question(text):
    question = text.strip()
    return (
        INITIAL.fullmatch(question)
        or SUBSCOPE.fullmatch(question)
        or MARGIN_FOLLOWUP.fullmatch(question)
    )


def scope_note(text, label):
    return bool(
        re.match(
            rf"^(?:the\s+)?{re.escape(label)}\s+segment\s+(?:consists of|includes|comprises)\b",
            text.strip(),
            re.IGNORECASE,
        )
    )


def same_date_header(text, doc):
    first = text.partition("\n")[0].strip(" |")
    try:
        end = date.fromisoformat(doc.period_end)
    except ValueError:
        return False
    month_day = end.strftime("%B") + f" {end.day}"
    return bool(re.fullmatch(rf"years? ended\s+{month_day},?", first, re.IGNORECASE))


def identified_table(blocks, doc, label, years):
    by_ordinal = {b.ordinal: b for b in blocks if b.document_id == doc.id}
    candidates = []
    for table in by_ordinal.values():
        if table.kind != "table" or not same_date_header(table.text, doc):
            continue
        caption = by_ordinal.get(table.ordinal - 1)
        if not caption or not re.search(r"\bsegments?\b", caption.text, re.IGNORECASE):
            continue
        scale = CAPTION_SCALE.search(caption.text)
        if not scale:
            continue
        currency = "USD" if scale[2] else "printed_dollar"
        options = list(table_operands(table.text, label, years))
        if grouped := metric_group_operands(table.text, label, years):
            options.append(grouped)
        if len(options) != 1:
            continue
        sales = options[0]["sales"]
        try:
            values = tuple(
                numeric(options[0][metric][y][0]) for metric in ("sales", "op") for y in years
            )
        except (ValueError, DecimalException):
            continue
        if min(values[:2]) <= 0 or (not scale[2] and not any("$" in sales[y][1] for y in years)):
            continue
        note = by_ordinal.get(table.ordinal - 2)
        cites = (
            [note, caption, table] if note and scope_note(note.text, label) else [caption, table]
        )
        candidates.append((cites, sales, values, scale[1].casefold(), currency))
    if len({(points, scale, currency) for _, _, points, scale, currency in candidates}) != 1:
        return None
    return max(candidates, key=lambda candidate: len(candidate[0]))


def render_sales(request, label, doc, pin, evidence, sales, scale, currency):
    year = doc.fiscal_year
    basis = f"{currency}_{scale}"
    audit = execute_worksheet(
        Worksheet(
            values=[
                {
                    "id": key,
                    "value": str(numeric(sales[y][0])),
                    "citation": "E1",
                    "quote": sales[y][1],
                    "unit": basis,
                    "label": f"FY{y} net sales",
                }
                for key, y in (("current", year), ("prior", year - 1))
            ],
            calculations=[
                {
                    "id": "change",
                    "label": "Sales change",
                    "expression": "current-prior",
                    "unit": basis,
                },
                {
                    "id": "rate",
                    "label": "Sales growth",
                    "expression": "change/prior*100",
                    "unit": "percent",
                },
            ],
        ),
        [evidence],
    )
    if audit["rejected"] or len(audit["results"]) != 2:
        return None
    change, rate = [Decimal(entry["value"]) for entry in audit["results"]]
    rounded = abs(rate).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    unit = SCALES[scale] + ("美元" if currency == "USD" else "（原表以 $ 列示）")
    previous, current = (numeric(sales[y][0]) for y in (year - 1, year))
    direction = "增加" if change > 0 else "减少" if change < 0 else "持平，变化为"
    text = (
        f"{label} FY{year} 净销售额比 FY{year - 1} {direction} **{abs(change):,f} {unit}**，"
        f"幅度为 **{rounded:.2f}%**。两年分部净销售额分别为 {previous:,f} 和 {current:,f}[E1]。"
    )
    intent = ResolvedIntent(
        question=request.question,
        tickers=[doc.ticker],
        fact_years=[year, year - 1],
        business_scope=label,
        metric="分部净销售额",
    )
    return finalize(request, intent, SALES_REASON, text, [evidence], {"E1": pin}, audit=audit)


def first_sales(request, store, match):
    label, year = match["label"].strip(), int(match["year"])
    catalog = store.catalog()
    owners = catalog.business_mentions(label, request.as_of, include_excluded=True)
    if len(owners) != 1 or label.casefold() != next(iter(owners)).casefold():
        return None
    ticker = next(iter(owners.values()))
    linked = {
        d
        for r in catalog.metadata(request.as_of)
        if r["ticker"] == ticker
        for name, ids in r.get("business_references", {}).items()
        if name.casefold() == label.casefold()
        for d in ids
    }
    docs = [
        d
        for d in catalog.filings
        if d.id in linked and d.fiscal_year == year and d.form in {"10-K", "10-K/A"}
    ]
    if len(docs) != 1 or docs[0].form != "10-K" or not docs[0].sha256:
        return None
    doc = docs[0]
    publication = store.publication(doc.id)
    if not publication:
        return None
    rows = [Block.model_validate(b["payload"]) for b in store.source_segment_blocks(doc.id, label)]
    table = identified_table(rows, doc, label, (year, year - 1))
    if not table:
        return None
    blocks, sales, _, scale, currency = table
    pin = PresentationCitation(
        document_id=doc.id,
        document_hash=doc.sha256,
        publication_id=publication["signature"],
        chunk_id=blocks[-1].id,
        spans=[PresentationSpan(block_id=b.id, start=b.start, end=b.end) for b in blocks],
    )
    items = rehydrate_citations({"E1": pin}, request, store)
    if not items:
        return None
    return render_sales(
        request, label, doc, pin, {"citation": "E1", **items["E1"]}, sales, scale, currency
    )


def follow_segment(prepared, store):
    request, context, previous = (
        prepared.request,
        prepared.planning_context,
        prepared.presentation_prior,
    )
    raw = request.question.strip()
    if start := INITIAL.fullmatch(raw):
        if (
            context is not None
            and context.latest_focus is None
            and not context.pending_clarification
        ):
            return first_sales(request, store, start)
        return None
    if (
        not context
        or not previous
        or previous.id != context.latest_focus_turn_id
        or not context.latest_focus
        or context.comparison_status != "inactive"
        or context.pending_clarification
        or not (prior := previous.result)
        or not prior.presentation
        or prior.error_code
        or prior.reason not in {SALES_REASON, MARGIN_REASON}
    ):
        return None
    items = rehydrate(prior.presentation, request, store)
    if not items or set(items) != {"E1"}:
        return None
    evidence = {"citation": "E1", **items["E1"]}
    pin = prior.presentation.citations["E1"]
    if prior.reason == SALES_REASON and MARGIN_FOLLOWUP.fullmatch(raw):
        if not (bound := propose_segment_margin(request, context, store.catalog())):
            return None
        intent, research, label = bound
        if not (
            result := verified_segment_margin(
                {
                    "segment_margin_reference": label,
                    "plan": research.model_dump(mode="json"),
                    "conversation_resolution": {"intent": intent.model_dump(mode="json")},
                    "runtime_evidence": [evidence],
                },
                store.block_payloads,
            )
        ):
            return None
        return finalize(
            request,
            intent,
            MARGIN_REASON,
            result["answer"],
            [evidence],
            {"E1": pin},
            previous.id,
            audit=result["arithmetic_audit"],
        )
    target = SUBSCOPE.fullmatch(raw)
    focus = context.latest_focus
    label = focus.business_scope or ""
    if (
        prior.reason != MARGIN_REASON
        or not target
        or target["label"].strip().casefold() != label.casefold()
        or not (
            description := next(
                (line for line in evidence["text"].splitlines() if scope_note(line, label)), None
            )
        )
    ):
        return None
    choices = {"compute": "计算", "storage": "存储", "database": "数据库"}
    categories = [
        local
        for word, local in choices.items()
        if re.search(rf"\b{word}\b", description, re.IGNORECASE)
    ]
    covered = (
        ("、".join(categories) + "等服务") if categories else f"年报列示的服务（{description}）"
    )
    category = target["category"].strip()
    heading = re.compile(rf"(?<!\w){re.escape(category)}(?!\w)", re.IGNORECASE)
    if any(
        heading.search(line.split("|", 1)[0])
        for line in evidence["text"].splitlines()
        if "|" in line
    ):
        return None
    text = (
        f"不能直接当作 {category} 业务利润率。已算的是整个 {label} 分部的经营利润率，"
        f"分部覆盖{covered}[E1]。所引分部表只有整项分部的净销售额和经营利润，"
        f"无法从这张表取得同口径的 {category} 业务收入和经营利润。"
    )
    intent = focus.model_copy(
        update={
            "question": request.question,
            "metric": f"{category} 业务利润率",
            "history_source_turn_ids": [previous.id],
        }
    )
    return finalize(
        request, intent, BOUNDARY_REASON, text, [evidence], {"E1": pin}, previous.id,
        outcome="insufficient_evidence",
    )


def finalize(request, intent, reason, text, evidence, pins, source_turn=None, *, audit=None,
             version=VERSION, source="src/finrag/agent/published_segment.py", outcome="answered", route=None):
    result = TurnResult(
        outcome=outcome,
        answer=text,
        route=route or ("reuse_evidence" if source_turn else "published_segment"),
        reason=reason,
        resolved_question=request.question,
        resolved_intent=intent,
        report_document_ids=sorted({pin.document_id for pin in pins.values()}),
        source_turn_ids=[source_turn] if source_turn else [],
        citation_map={
            cite: {
                "document_id": pin.document_id,
                **({"source_turn_id": source_turn} if cite == "E1" and source_turn else {}),
            }
            for cite, pin in pins.items()
        },
        presentation=PresentationSnapshot(
            as_of=request.as_of,
            statements=[text],
            citations=pins,
        )
        if outcome == "answered"
        else None,
        prompt_id=version,
        pending_action="clear",
    )
    generation = {
        "answer": text,
        "prompt_version": version,
        "model_called": False,
        "structured_answer": {
            "sections": [
                {
                    "need_id": "n1",
                    "status": "supported",
                    "answer": text,
                    "citations": list(pins),
                    "missing_evidence": [],
                }
            ],
            "limitations": [],
        },
        **({"arithmetic_audit": audit} if audit else {}),
        "source": source,
    }
    return result, evidence, generation
