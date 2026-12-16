"""Reconcile an issuer's reported non-GAAP FCF with a source-bound gross-cash proxy."""

import re
from datetime import date

from finrag.agent.scope import explicit_fiscal_years
from finrag.answering.cash_flow import NET_CASH, annual_cash_columns, read_amount
from finrag.answering.generation import Answer, Section, validate_sections
from finrag.answering.statement_lookup import SCALES, UNITS
from finrag.financial.delivery import CASH_PPE_PROXY, binds_metric
from finrag.financial.followup import names_in, without_issuers, without_years
from finrag.financial.store import read_facts
from finrag.financial.tools import Target, ToolCall, execute_tool, valid_receipt
from finrag.retrieval.context import complete_cited_blocks

VERSION = "verified-cash-reconciliation-v1"
REPORTED = re.compile(
    r"(?:那|那么)?\s*(?:公司|他们|它|管理层|年报)?\s*(?:自己|自行|正式)?\s*"
    r"(?:披露|报告|定义)的?\s*自由现金流(?:是)?(?:多少|什么)?"
    r"|(?:what (?:is|was) )?(?:its |the )?(?:(?:company|issuer)[- ]reported|reported) (?:free cash flow|fcf)(?: (?:in|for))?",
    re.IGNORECASE,
)
COMPARE = re.compile(
    r"(?:并?(?:且|请)?(?:解释|说明))?\s*(?:为什么|为何|怎么)?\s*"
    r"(?:和|跟|与|同)\s*(?:我(?:们)?|你)?\s*(?:刚才?|先前|之前|上轮|上一轮)(?:算的|计算的|的)?"
    r"(?:数字|数值|金额|结果|口径|代理值|数)?\s*(?:不一样|不同|不一致|对不上|有差额)"
    r"|(?:and )?(?:explain )?why (?:does it differ from|is it different from|it differs from) "
    r"(?:the |our |my )?(?:prior|earlier|previous) (?:proxy|calculation|figure|number)",
    re.IGNORECASE,
)
NET_PURCHASES = re.compile(
    r"purchases? of property(?:, plant,?)? and equipment,? net of proceeds from sales and incentives",
    re.IGNORECASE,
)
DEFINITION = re.compile(
    r"(?:cash flow from operations|operating cash flow|net cash provided by "
    r"\(used in\) operating activities) (?:reduced by|less|minus) [“\"]?"
    + NET_PURCHASES.pattern, re.IGNORECASE,
)
SCALE = {"thousands": 3, "millions": 6, "billions": 9}
CLAUSES = re.compile(r"[，,；;。！？?!]")


def bind_comparison(question, context, catalog, plan):
    """Use user-backed history for scope only. Current sources must prove all amounts."""
    if not context or context.pending_clarification or context.comparison_status != "inactive":
        return None
    prior, turn_id = context.latest_focus, context.latest_focus_turn_id
    if not prior or not turn_id or prior.metric != "fcf" or prior.formula != "fcf":
        return None
    if len(prior.tickers) != 1 or prior.business_scope != "consolidated" or len(plan["companies"]) != 1:
        return None
    ticker, = prior.tickers
    as_of = date.fromisoformat(plan["as_of"])
    years = explicit_fiscal_years(question)
    origin = next((row.question for row in context.recent_users if row.turn_id == turn_id), "")
    explicit_issuers = names_in(question, catalog, as_of)
    if (
        names_in(origin, catalog, as_of) != {ticker}
        or not CASH_PPE_PROXY.search(origin) or not binds_metric("fcf", "fcf", origin)
        or (explicit_issuers and explicit_issuers != {ticker})
        or catalog.explicit_exclusions(question, as_of) or plan["excluded_tickers"]
        or catalog.business_mentions(question, as_of)
        or len(years) != 1 or not years <= set(prior.fact_years)
    ):
        return None
    clauses = [part for clause in CLAUSES.split(without_issuers(question, catalog, as_of))
               if (part := without_years(clause))]
    if len(clauses) != 2 or not REPORTED.fullmatch(clauses[0]) or not COMPARE.fullmatch(clauses[1]):
        return None
    year, = years
    company, = plan["companies"]
    if company["ticker"] != ticker or company["report_years"] != [year]:
        return None
    filings = [f for f in catalog.filings if f.ticker == ticker and f.fiscal_year == year
               and f.filed_at <= as_of.isoformat() and f.form in {"10-K", "10-K/A"}]
    if len(filings) != 1 or filings[0].id not in context.prior_report_ids or filings[0].form != "10-K":
        return None
    return filings[0], turn_id


def reconciliation_rows(table, definition, period_end):
    if not DEFINITION.search(" ".join(definition.split())):
        return None
    reported_units = {
        (match[1].casefold(), (match[2] or "").casefold())
        for item in re.findall(r"\(in [^()]+\)", definition, re.IGNORECASE)
        if (match := UNITS.fullmatch(item))
    }
    if len(reported_units) != 1:
        return None
    units, currency = reported_units.pop()
    rows = [[part.strip() for part in line.split("|")] for line in table.splitlines()]
    if not (columns := annual_cash_columns(rows, period_end)):
        return None
    dates, slot, start = columns
    if printed := UNITS.fullmatch(" ".join(filter(None, rows[start]))):
        if (printed[1].casefold(), (printed[2] or "").casefold()) != (units, currency):
            return None
        start += 1
    values = {}
    for row in rows[start:]:
        label = " ".join(row[0].casefold().split())
        if NET_PURCHASES.fullmatch(label):
            key = "net_purchases"
        elif label == "free cash flow":
            key = "reported"
        elif (cash := NET_CASH.fullmatch(label)) and cash[1] == "operating" and not cash[2]:
            key = "operating_cash"
        else:
            continue
        amount = read_amount(row, dates, slot)
        if key in values or amount is None or (not currency and key == "reported" and "$" not in row):
            return None
        values[key] = amount
    if len(values) != 3 or values["net_purchases"] > 0 or (
        values["operating_cash"] + values["net_purchases"] != values["reported"]
    ):
        return None
    return values["reported"], values["operating_cash"], -values["net_purchases"], units, currency


def verified_cash_reconciliation(data, context, catalog, store):
    plan, evidence = data["plan"], data["runtime_evidence"]
    question = data["inputs"]["original_question"]
    if not 1 <= len(plan["needs"]) <= 2 or not (binding := bind_comparison(question, context, catalog, plan)):
        return None
    filing, turn_id = binding
    items = [item for item in evidence if item["document_id"] == filing.id and "free cash flow" in item["text"].casefold()]
    candidates = []
    for cite, blocks in complete_cited_blocks(items, store.block_payloads).items():
        table_by_ordinal = {block.ordinal: block for block in blocks.values()}
        for block in blocks.values():
            caption = table_by_ordinal.get(block.ordinal - 1)
            if not caption or block.kind != "table" or block.section != caption.section:
                continue
            if parsed := reconciliation_rows(block.text, caption.text, filing.period_end):
                candidates.append((parsed, cite))
    if not candidates or len({parsed for parsed, _ in candidates}) != 1:
        return None
    (reported, operating, net_purchases, units, printed_currency), cite = candidates[0]
    cutoff = date.fromisoformat(plan["as_of"])
    task = ToolCall(operation="fcf", targets=[Target(ticker=filing.ticker, year=filing.fiscal_year)])
    documents = [filing.id]
    receipt = execute_tool(task, read_facts(store, task, cutoff, documents), cutoff, documents)
    if receipt.error_code or receipt.missing or not valid_receipt(task, receipt, cutoff, documents):
        return None
    computed, = receipt.values
    cash, gross = computed.operands
    operands = (cash, gross)
    if (
        operating.scaleb(SCALE[units]) != cash.value
        or printed_currency not in {"", "usd", "dollars", "u.s. dollars"}
        or any(
            fact.currency != "USD" or fact.end.isoformat() != filing.period_end
            or fact.filed.isoformat() != filing.filed_at or fact.document_hash != filing.sha256
            or fact.accession != filing.accession or fact.basis != "original_annual"
            or fact.source_url != filing.source_url or fact.report_fy != filing.fiscal_year
            for fact in operands
        )
    ):
        return None
    difference = reported - computed.value.scaleb(-SCALE[units])
    if difference < 0 or difference != gross.value.scaleb(-SCALE[units]) - net_purchases:
        return None
    zh = bool(re.search(r"[\u3400-\u9fff]", question))
    scale = SCALES[units] + "美元" if zh else f"{units} USD"
    reported_answer = (
        f"{filing.ticker} FY{filing.fiscal_year} 公司披露的自由现金流是 **{reported:,f} {scale}**"
        f"（经营现金流 {operating:,f} − 固定资产净购置 {net_purchases:,f}）[{cite}]。"
        if zh else
        f"{filing.ticker} FY{filing.fiscal_year} reported free cash flow is **{reported:,f} {scale}**"
        f" (operating cash flow {operating:,f} minus net purchases {net_purchases:,f}) [{cite}]."
    )
    links = " ".join(
        f"[{label}]({fact.source_url}#{fact.anchor})"
        for label, fact in zip(
            ("经营现金流", "购建固定资产") if zh else ("Operating cash flow", "Gross cash purchases"),
            (cash, gross),
            strict=True,
        )
    )
    proxy = computed.value.scaleb(-SCALE[units])
    bridge_answer = (
        f"按上轮的现金购置毛额口径复算，代理值是 **{proxy:,f} {scale}**。{links} "
        f"公司披露值与该代理值相差 **{difference:+,f} {scale}**。"
        f"差额来自公司口径从购置毛额中扣除的资产出售和激励所得[{cite}]。"
        if zh else
        f"Recalculating the prior basis with gross cash purchases gives **{proxy:,f} {scale}**. {links} "
        f"The reported amount differs by **{difference:+,f} {scale}** because the reported "
        f"basis deducts proceeds from asset sales and incentives from gross purchases [{cite}]."
    )
    result = f"{reported_answer}\n\n{bridge_answer}"
    needs = plan["needs"]
    if len(needs) == 1:
        parts = [result]
    else:
        matchers = [REPORTED, COMPARE]
        excerpts = [
            without_years(without_issuers(need["source_quote"], catalog, cutoff)) for need in needs
        ]
        slots = [next((i for i, matcher in enumerate(matchers) if matcher.fullmatch(excerpt)), None)
                 for excerpt in excerpts]
        if set(slots) != {0, 1}:
            return None
        parts = [(reported_answer, bridge_answer)[slot] for slot in slots]
    sections = [
        Section(need_id=need["id"], status="supported", answer=part, citations=[cite], missing_evidence=[])
        for need, part in zip(needs, parts, strict=True)
    ]
    verified = validate_sections(Answer(sections=sections), plan, evidence)
    return {
        "answer": result, "structured_answer": verified.model_dump(mode="json"),
        "prompt_version": VERSION, "model_called": False, "structural_validation": "verified reconciliation",
        "arithmetic_audit": {"prior_formula_turn_id": turn_id, "document_id": filing.id, "citation": cite,
                             "reported": str(reported), "gap": str(difference), "units": units,
                             "proxy": receipt.model_dump(mode="json")},
        "source": "src/finrag/financial/cash_reconciliation.py",
    }
