"""Reconcile signed inventory valuation effects to a consolidated gross-profit bridge."""

import re
from decimal import ROUND_HALF_UP, Decimal, DecimalException

from finrag.answering.calculations import Worksheet, execute_worksheet, numeric
from finrag.answering.segment_margin import YEAR_HEADER, row_amounts, year_columns
from finrag.answering.statement_lookup import SCALES, TITLE, UNITS, column_date
from finrag.retrieval.context import complete_cited_blocks

INVENTORY = r"(?:存货|库存)(?:的)?(?:减值|减记|跌价准备)"
AMOUNT_REQUEST = re.compile(
    rf"(?:其中|这部分|毛利(?:变化|改善|增量)中)[，,\s]*(?:有)?多少(?:是|来自|属于|由)"
    rf"(?:把)?(?:以前|前期|之前)?(?:的)?{INVENTORY}(?:在销售时)?"
    r"(?:转回(?:来)?|释放|造成的|带来的影响)(?:了)?[？?。]?"
)
ATTRIBUTION_REQUEST = re.compile(
    r"(?:那[，,\s]*)?(?:其余|剩余|剩下)(?:的|部分)?(?:我)?(?:就)?(?:能|可以|是否能)?"
    r"(?:都|全部)(?:算(?:作|成)?|归因于|归给)(?:是)?需求(?:变好|转好|改善|回升|增长)(?:了)?"
    r"(?:[，,\s]*(?:可以吗|行吗|对吗))?[？?。]?"
)
GROSS_AMOUNT = re.compile(
    r"(?:合并)?毛利(?:金额|额|润)?|(?:consolidated )?gross (?:profit|margin amount)|gross_profit",
    re.IGNORECASE,
)
CONSOLIDATED = re.compile(
    r"(?:公司(?:整体|合并)(?:口径|[（(]合并(?:口径|报表)?[）)])?|合并(?:口径|报表)?|consolidated)",
    re.IGNORECASE,
)
EFFECT = re.compile(r"provision to write down inventor(?:y|ies) to (?:nrv|net realizable value)", re.IGNORECASE)
LOWER = re.compile(r"lower costs from (?:the )?sale of inventor(?:y|ies) written down in prior periods", re.IGNORECASE)
MDNA_UNITS = re.compile(
    r"\ball tabular (?:U\.S\. )?dollar amounts (?:are )?in (thousands|millions|billions)\b",
    re.IGNORECASE,
)
GROSS_LABELS = {"gross margin", "gross profit"}
EFFECT_HEADER = re.compile(r"(?:for the )?years? ended", re.IGNORECASE)
DRIVERS = {
    "平均售价上升": re.compile(r"increases? in average selling prices|higher average selling prices", re.IGNORECASE),
    "制造成本下降": re.compile(r"manufacturing cost reductions?|lower manufacturing costs", re.IGNORECASE),
}
VERSION = "verified-inventory-gross-profit-bridge-v1"


def table_rows(block):
    return [[cell.strip() for cell in line.split("|")] for line in block.text.splitlines()]


def net_inventory_effects(table, years):
    rows = table_rows(table)
    if len(rows) != 4 or not EFFECT_HEADER.fullmatch(rows[0][0]):
        return None
    columns = year_columns(rows[0][1:])
    if (
        not set(years) <= set(columns) or max(columns) != years[0]
        or not EFFECT.fullmatch(rows[1][0]) or not LOWER.fullmatch(rows[2][0])
        or rows[3][0].casefold() not in {"", "net impact", "total"}
        or "$" not in rows[3][1:]
    ):
        return None
    amounts = [
        row_amounts(["0" if cell in {"—", "–", "-"} else cell for cell in row], len(columns))
        for row in rows[1:]
    ]
    if any(row is None for row in amounts):
        return None
    try:
        for charge, benefit, net in zip(*(map(numeric, row) for row in amounts), strict=True):
            if charge > 0 or benefit < 0 or charge + benefit != net:
                return None
        net = tuple(numeric(amounts[2][columns.index(y)]) for y in years)
    except (ValueError, DecimalException):
        return None
    return net, "|".join(rows[3])


def gross_amounts(table, period_end):
    rows = table_rows(table)
    if not rows or not YEAR_HEADER.search(rows[0][0]):
        return None
    ends = [column_date(cell) for cell in rows[0][1:] if cell]
    current = column_date(period_end)
    if (
        not current or not 2 <= len(ends) <= 4 or None in ends
        or len(set(ends)) != len(ends) or max(ends) != current
    ):
        return None
    prior = sorted(ends)[-2]
    if not 350 <= (current - prior).days <= 380:
        return None
    matches = [row for row in rows[1:] if row[0].casefold() in GROSS_LABELS]
    if len(matches) != 1 or not (values := row_amounts(matches[0], len(ends))):
        return None
    if not any(row[0].casefold() in {"revenue", "net revenue", "net sales"} and "$" in row for row in rows[1:]):
        return None
    try:
        amounts = numeric(values[ends.index(current)]), numeric(values[ends.index(prior)])
    except (ValueError, DecimalException):
        return None
    return amounts, "|".join(matches[0])


def source_parts(citations, filing, years):
    """Find the report-specific values, accounting language, and separately printed units."""
    blocks = {}
    for citation, admissible in citations.items():
        for block in admissible.values():
            if block.document_id == filing.id:
                blocks.setdefault(block.ordinal, (citation, block))
    effects, gross, driver = [], [], None
    for ordinal, (citation, block) in blocks.items():
        if block.kind == "table" and block.section == "Item 7":
            if not (item := net_inventory_effects(block, years)):
                continue
            preceding = blocks.get(ordinal - 1)
            if not preceding or preceding[1].section != "Item 7" or preceding[1].kind != "text":
                continue
            explanation = preceding[1].text.casefold()
            if not all(term in explanation for term in ("gross margin", "lower costs", "prior periods", "write-down")):
                continue
            units = {}
            for c, note in blocks.values():
                if note.section == "Item 7" and note.ordinal < ordinal and (m := MDNA_UNITS.search(note.text)):
                    units.setdefault(m[1].casefold(), c)
            if len(units) == 1:
                scale, units_cite = next(iter(units.items()))
                effects.append((item, citation, scale, preceding[0], units_cite))
        elif block.kind == "table" and block.section == "Item 8":
            title, unit = blocks.get(ordinal - 2), blocks.get(ordinal - 1)
            if not title or not unit or not TITLE.fullmatch(title[1].text.strip()):
                continue
            if title[1].section != "Item 8" or unit[1].section != "Item 8":
                continue
            if (u := UNITS.fullmatch(unit[1].text.strip())) and (item := gross_amounts(block, filing.period_end)):
                gross.append((item, citation, u[1].casefold(), unit[0]))
        elif block.kind == "text" and block.section == "Item 7":
            text = block.text.casefold()
            if not text.startswith("consolidated gross margin") or not all(str(y) in text for y in years):
                continue
            # Match factors within the explanatory clause of an improvement sentence.
            cause = re.search(r"\bimproved\b[^.]*?\bprimarily due to\b([^.]+)", text)
            if not cause or re.search(r"\b(?:not|rather than|instead of|offset)\b", cause[1]):
                continue
            factors = tuple(label for label, expression in DRIVERS.items() if expression.search(cause[1]))
            if factors:
                driver = citation, factors
    if (
        not effects or not gross
        or len({(item[0], scale) for item, _, scale, *_ in effects}) != 1
        or len({(item[0], scale) for item, _, scale, _ in gross}) != 1
    ):
        return None
    return effects[0], gross[0], driver


def verified_inventory_bridge(data, context, catalog, read_blocks):
    question = data["inputs"]["original_question"].strip()
    attribution = bool(ATTRIBUTION_REQUEST.fullmatch(question))
    if not attribution and not AMOUNT_REQUEST.fullmatch(question):
        return None
    intent = (data.get("conversation_resolution") or {}).get("intent") or {}
    focus, plan = context.latest_focus, data["plan"]
    metric = intent.get("metric") or ""
    tickers = intent.get("tickers") or []
    years = sorted(set(intent.get("fact_years") or []), reverse=True)
    if (
        len(tickers) != 1 or len(years) != 2 or years[0] - years[1] != 1
        or not re.search(INVENTORY, metric) or not CONSOLIDATED.fullmatch(intent.get("business_scope") or "")
        or not focus or focus.tickers != tickers or set(focus.fact_years) != set(years)
        or not CONSOLIDATED.fullmatch(focus.business_scope or "")
        or context.latest_focus_turn_id not in intent.get("history_source_turn_ids", [])
        or context.pending_clarification or context.comparison_status != "inactive"
        or not 1 <= len(plan["needs"]) <= 2
        or [row["ticker"] for row in plan["companies"]] != tickers
        or years[0] not in plan["companies"][0]["report_years"]
    ):
        return None
    if not (re.search(INVENTORY, focus.metric or "") if attribution else GROSS_AMOUNT.fullmatch(focus.metric or "")):
        return None
    eligible = {
        f.id: f for f in catalog.filings if f.ticker == tickers[0] and f.fiscal_year == years[0]
        and f.filed_at <= plan["as_of"] and f.form in {"10-K", "10-K/A"}
    }
    evidence = [e for e in data["runtime_evidence"] if e["document_id"] in eligible]
    document_ids = {e["document_id"] for e in evidence}
    if len(document_ids) != 1:
        return None
    filing = eligible[next(iter(document_ids))]
    receipts = complete_cited_blocks(evidence, read_blocks)
    if not (parts := source_parts(receipts, filing, years)):
        return None
    return calculate_bridge(data, years, parts, attribution)


def references(ids):
    return "".join(f"[{citation}]" for citation in dict.fromkeys(ids))


def calculate_bridge(data, years, parts, attribution):
    (effect, effect_cite, scale, note_cite, mdna_unit_cite), (gross, gross_cite, gross_scale, gross_unit_cite), driver = parts
    if scale != gross_scale or (attribution and driver is None):
        return None
    unit = f"printed_dollar_{scale}"
    audit = execute_worksheet(
        Worksheet(
            values=[
                {"id": f"{label}_{period}", "value": str(amount), "citation": citation,
                 "quote": quote, "label": f"{label} FY{year}", "unit": unit}
                for label, (amounts, quote), citation in (
                    ("effect", effect, effect_cite), ("gross", gross, gross_cite)
                )
                for period, amount, year in zip(("current", "prior"), amounts, years, strict=True)
            ],
            calculations=[
                {"id": "bridge", "label": "Change in net inventory effect",
                 "expression": "effect_current-effect_prior", "unit": unit},
                {"id": "improvement", "label": "Gross-profit change",
                 "expression": "gross_current-gross_prior", "unit": unit},
                {"id": "share", "label": "Inventory bridge share",
                 "expression": "bridge/improvement*100", "unit": "percent"},
                {"id": "residual", "label": "Unallocated remainder",
                 "expression": "improvement-bridge", "unit": unit},
            ],
        ),
        data["runtime_evidence"],
    )
    if audit["rejected"] or len(audit["results"]) != 4:
        return None
    bridge, improvement, share, residual = (Decimal(r["value"]) for r in audit["results"])
    if not 0 <= bridge <= improvement or improvement <= 0:
        return None
    printed_unit = f"{SCALES[scale]}（原表以 $ 列示）"
    evidence = [effect_cite, gross_cite, note_cite, mdna_unit_cite, gross_unit_cite]
    cites = references(evidence)
    current, prior = years
    if attribution:
        driver_cite, factors = driver
        main = (
            f"不能把剩余的 **{residual:,f} {printed_unit}** 全部归给需求。"
            f"合并毛利增加 {improvement:,f}，扣除库存减记相关净影响的改善 {bridge:,f}，得到这个差额{cites}。"
        )
        detail = f"这是未分解的残差。年报还提到{'和'.join(factors)}，所引披露没有单独量化需求贡献[{driver_cite}]。"
        evidence.append(driver_cite)
    else:
        ratio = share.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        main = (
            f"库存减记相关净影响改善 **{bridge:,f} {printed_unit}**，"
            f"约占合并毛利增加 {improvement:,f} 的 **{ratio:.2f}%**{cites}。"
        )
        now, then = effect[0]
        detail = (
            f"FY{prior} 的净影响为 {then:+,f}，FY{current} 为 {now:+,f}。"
            f"两年的净额都包含当期减记和出售此前已减记库存时的较低销售成本；"
            f"后者来自出售时结转的成本，并非把库存账面值调高{references([effect_cite, note_cite])}。"
        )
    text = main + detail
    needs = data["plan"]["needs"]
    parts = [text]
    if len(needs) == 2:
        question = data["inputs"]["original_question"].strip()
        primary = [need["id"] for need in needs if need.get("source_quote", "").strip() == question]
        if len(primary) != 1:
            return None
        baseline = (
            f"合并毛利从 FY{prior} 的 {gross[0][1]:,f} 增至 FY{current} 的 "
            f"{gross[0][0]:,f} {printed_unit}，库存减记相关净影响同期改善 "
            f"{bridge:,f} {printed_unit}{cites}。"
        )
        parts = [text if need["id"] == primary[0] else baseline for need in needs]
    return {
        "answer": text,
        "prompt_version": VERSION,
        "model_called": False,
        "structured_answer": {"sections": [
            {"need_id": need["id"], "status": "supported", "answer": section,
             "citations": list(dict.fromkeys(evidence)), "missing_evidence": []}
            for need, section in zip(needs, parts, strict=True)
        ], "limitations": []},
        "structural_validation": "verified gross-profit and signed inventory bridge with separately confirmed units",
        "arithmetic_audit": audit,
        "source": "src/finrag/answering/inventory_bridge.py",
    }
