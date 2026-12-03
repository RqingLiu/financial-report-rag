"""Resolve the reported customers of one issuer without inventing identities."""

import re
from decimal import Decimal

from finrag.agent.planner import ConfirmedContext
from finrag.agent.presentation import CHINESE_ROWS, rehydrate_citations
from finrag.agent.published_segment import finalize
from finrag.agent.scope import explicit_fiscal_years
from finrag.agent.state import PresentationCitation, PresentationSpan
from finrag.answering.statement_lookup import column_date
from finrag.core.models import Block

REASON = "customer_end_use_not_disclosed"
VERSION = "customer-end-use-disclosure-v1"
COUNT_WORDS = {"a": 1, "one": 1, "another": 1, "two": 2, "three": 3, "four": 4, "five": 5}
COUNTER = r"(?:FY\s*(?:20\d\d|\d\d)|(?:20\d\d)\s*财年)"
ZH_REFERENCE = re.compile(
    rf"(?:(?:我)?(?:说的|指的)?(?:是|指)\s*)?{COUNTER}\s*(?:的)?\s*"
    r"(?:这|那)\s*(?P<number>[一二两三四五六七八九1-9])\s*"
    r"(?:家|个)\s*(?:匿名|披露的)?\s*(?:直接)?\s*(?:客户)?",
    re.IGNORECASE,
)
ZH_END_USE = re.compile(
    r"(?:(?:能否|能|能不能|可以)(?:确定|判断|看出)(?:它们|他们|这几家)?(?:是|是不是|是否是|是否为)?"
    r"|(?:它们|他们|这几家)?(?:是不是|是否为|是))\s*(?:最终|终端)用户(?:吗|么)?"
    r"(?:\s*[，,]\s*(?:还是|或是)(?:渠道|经销商|转售商))?"
    r"|(?:它们|他们|这些客户)?(?:是)?(?:自己用|自用)[，,\s]*(?:还是|或是)(?:转卖|转售|经销)(?:给别人)?"
)
EN_REFERENCE = re.compile(
    r"(?:I mean |I am referring to )?(?:the|those) (?P<number>one|two|three|four|five|[1-9]) "
    r"(?:anonymous )?(?:direct )?customers (?:in|from) FY\s*(?:20\d\d|\d\d)",
    re.IGNORECASE,
)
EN_END_USE = re.compile(
    r"(?:can (?:we|you) (?:tell|determine) (?:whether|if) (?:those customers|they) are|are they) "
    r"(?:end|final) users(?: or (?:resellers|distributors))?",
    re.IGNORECASE,
)
NO_IDENTITIES = re.compile(
    r"(?:不用|别|不要)(?:去)?猜(?:名字|身份|名称)|(?:no need to|do not|don['’]t) guess (?:their )?(?:names|identities)",
    re.IGNORECASE,
)
CUSTOMER = re.compile(r"客户|\bcustomers?\b", re.IGNORECASE)
DIRECT_MENTION = re.compile(r"直接客户|\bdirect customers?\b", re.IGNORECASE)
INDIRECT_MENTION = re.compile(r"间接客户|\bindirect customers?\b", re.IGNORECASE)
EXCLUDED_DIRECT = re.compile(
    r"(?:不是|不看|排除|不含|非)\s*直接客户|\b(?:not|exclude|excluding|except)\s+(?:the\s+)?direct customers?\b",
    re.IGNORECASE,
)
CONCENTRATION = re.compile(
    r"^(?:direct customers?\s*[-–—:]\s*)?(?:for|in) fiscal year (?P<year>20\d\d),\s*(?P<detail>.+)",
    re.IGNORECASE,
)
SHARE = re.compile(
    r"sales to (?P<count>a|one|another|two|three|four|five) direct customer(?P<plural>s)? "
    r"(?P<each>each )?(?:represented|accounted for) (?P<share>\d{1,3}(?:\.\d{1,4})?)\s*% "
    r"of (?:our )?total (?P<denom>(?:net )?(?:revenue|sales))\b",
    re.IGNORECASE,
)
DIRECT = re.compile(
    r"^we refer to customers who purchase products directly from [^.!?]+? as direct customers\b",
    re.IGNORECASE,
)
INDIRECT = re.compile(
    r"(?:we refer to indirect customers as those|we (?:also )?have indirect customers,) "
    r"who purchase products through our direct customers\b",
    re.IGNORECASE,
)
INDIRECT_DETAIL = re.compile(
    r"^indirect customers(?:\s*[-–—:])?.*\bindirect customers primarily purchase "
    r"our products through system integrators and distributors\b",
    re.IGNORECASE | re.DOTALL,
)
TABLE_CAPTION = re.compile(
    r"^(?:direct customers\s*[-–—:]\s*)?sales to direct customers (?:which|that) represented "
    r"\d{1,3}\s*% or more of (?:our )?total (?:net )?(?:revenue|sales)\b.*following table[:.\s]*$",
    re.IGNORECASE | re.DOTALL,
)
TABLE_ROW = re.compile(r"direct customer [A-Z0-9]{1,4}", re.IGNORECASE)
PERCENT_CELL = re.compile(r"(\d{1,3}(?:\.\d{1,4})?)\s*(%)?")


def customer_use_request(text):
    """Recognize an explicitly period-scoped customer reference plus an end-use question."""
    parts = []
    for part in re.split(r"[。.!！？?；;]+", text):
        part = part.strip()
        if prefix := NO_IDENTITIES.match(part):
            tail = part[prefix.end():].strip()
            if not tail:
                continue
            if tail.startswith((",", "，")):
                part = tail[1:].strip()
        if part:
            parts.append(part)
    if len(parts) != 2:
        return None
    for reference, role, english in (
        (ZH_REFERENCE, ZH_END_USE, False), (EN_REFERENCE, EN_END_USE, True),
    ):
        if (match := reference.fullmatch(parts[0])) and role.fullmatch(parts[1]):
            years = explicit_fiscal_years(parts[0])
            if len(years) != 1:
                return None
            value = match["number"].casefold()
            count = int(value) if value.isdecimal() else (COUNT_WORDS if english else CHINESE_ROWS)[value]
            return next(iter(years)), count, english
    return None


def reported_shares(text, year):
    match = CONCENTRATION.match(text.lstrip(" •"))
    if not match or int(match["year"]) != year:
        return None
    annual = re.split(r"\.(?=\s|$)", match["detail"], maxsplit=1)[0].strip()
    shares, denominators = [], set()
    offset = 0
    for item in SHARE.finditer(annual):
        gap = annual[offset:item.start()]
        if (offset == 0 and gap) or (offset and not re.fullmatch(r",?\s+and\s+|,\s+", gap, re.IGNORECASE)):
            return None
        count = COUNT_WORDS[item["count"].casefold()]
        if (count > 1) != bool(item["each"] and item["plural"]):
            return None
        if count == 1 and (item["each"] or item["plural"]):
            return None
        denominators.add(item["denom"].casefold())
        shares.extend([Decimal(item["share"])] * count)
        offset = item.end()
    tail = annual[offset:]
    if tail and not re.fullmatch(r",\s+all of which were primarily attributable to [^.!?]+", tail, re.IGNORECASE):
        return None
    if not shares or len(denominators) != 1 or min(shares) <= 0 or sum(shares) > 100:
        return None
    return tuple(sorted(shares, reverse=True))


def table_shares(text, period_end):
    lines = text.splitlines()
    if len(lines) < 3 or lines[0].strip(" |").casefold() not in {"year ended", "years ended"}:
        return None
    periods = [column_date(cell) for cell in lines[1].split("|") if cell.strip()]
    date = column_date(period_end)
    if not periods or None in periods or len(set(periods)) != len(periods) or date != max(periods):
        return None
    index = periods.index(date)
    names, shares = set(), []
    for line in lines[2:]:
        name, *cells = (cell.strip() for cell in line.split("|"))
        if not TABLE_ROW.fullmatch(name) or name.casefold() in names:
            return None
        names.add(name.casefold())
        values = []
        iterator = iter(cell for cell in cells if cell)
        for cell in iterator:
            if cell == "*":
                values.append(None)
            elif (match := PERCENT_CELL.fullmatch(cell)) and (match[2] or next(iterator, None) == "%"):
                values.append(Decimal(match[1]))
            else:
                return None
        if len(values) != len(periods):
            return None
        if values[index] is not None:
            shares.append(values[index])
    if not shares or min(shares) <= 0 or sum(shares) > 100:
        return None
    return tuple(sorted(shares, reverse=True))


def source_disclosures(rows, filing, count):
    definitions, concentrations, extra = [], {}, []
    local = [
        b for b in (Block.model_validate(row["payload"]) for row in rows)
        if b.document_id == filing.id and b.section in {"Item 7", "Item 8", "Item 15"}
        and len(b.text) <= 2500
    ]
    blocks = {b.ordinal: b for b in local}
    if len(blocks) != len(local):
        return None
    for block in blocks.values():
        if block.kind != "text":
            continue
        text = block.text.lstrip(" •")
        if DIRECT.search(text) and INDIRECT.search(text):
            definitions.append(block)
        if shares := reported_shares(text, filing.fiscal_year):
            concentrations.setdefault(shares, []).append([block])
        table = blocks.get(block.ordinal + 1)
        if (
            TABLE_CAPTION.fullmatch(text) and table and table.kind == "table" and table.section == block.section
            and (shares := table_shares(table.text, filing.period_end))
        ):
            concentrations.setdefault(shares, []).append([block, table])
        if INDIRECT_DETAIL.search(text):
            extra.append(block)
    if not definitions or len(concentrations) != 1:
        return None
    shares, source_blocks = next(iter(concentrations.items()))
    if len(shares) != count:
        return None
    # Prefer the definition and concentration disclosure presented in the same section.
    score = lambda b: (b.section in {"Item 8", "Item 15"}, -b.ordinal)
    source = max(source_blocks, key=lambda parts: score(parts[0]))
    definition = max(definitions, key=lambda b: (b.section == source[0].section, *score(b)))
    return shares, [source, [definition], *([extra[:1]] if extra else [])]


def customer_end_use(prepared, store):
    request, context = prepared.request, prepared.planning_context
    parsed = customer_use_request(request.question)
    if (
        not parsed or not context or not (focus := context.latest_focus)
        or not context.recent_users or context.recent_users[-1].turn_id != context.latest_focus_turn_id
        or not focus.metric or not CUSTOMER.search(focus.metric) or len(focus.tickers) != 1
        or context.pending_clarification or context.comparison_status != "inactive"
        or request.reading_context
    ):
        return None
    year, count, english = parsed
    if year not in focus.fact_years or not context.prior_report_ids:
        return None
    current_binding = (request.question, focus.metric, context.recent_users[-1].question)
    earlier_binding = tuple(turn.question for turn in context.recent_users[:-1])
    if any(INDIRECT_MENTION.search(text) or EXCLUDED_DIRECT.search(text) for text in current_binding) or not any(
        DIRECT_MENTION.search(text) and not INDIRECT_MENTION.search(text) and not EXCLUDED_DIRECT.search(text)
        for text in (*current_binding, *earlier_binding)
    ):
        return None
    issuer = focus.tickers[0]
    catalog = store.catalog()
    docs = [
        d for d in catalog.filings
        if d.form in {"10-K", "10-K/A"} and d.ticker == issuer
        and d.fiscal_year == year and d.filed_at <= str(request.as_of)
    ]
    if len(docs) != 1 or docs[0].form != "10-K" or docs[0].id not in context.prior_report_ids:
        return None
    doc = docs[0]
    if not doc.sha256 or not (publication := store.publication(doc.id)):
        return None
    # Confirm the issuer, report year and cutoff before opening the disclosure search.
    scope = ConfirmedContext.model_validate(request.confirmed_context or {})
    companies = {c.ticker: c.report_years for c in scope.companies or []}
    if scope.ticker:
        companies[scope.ticker] = scope.report_years or []
    years = companies.get(doc.ticker) if companies else scope.report_years
    if (
        doc.ticker in scope.excluded_tickers or (companies and set(companies) != {doc.ticker})
        or (years and year not in years)
        or (scope.report_document_id and scope.report_document_id != doc.id)
    ):
        return None
    if not (verified := source_disclosures(store.source_customer_disclosures(doc.id), doc, count)):
        return None
    shares, blocks = verified
    pins = {
        f"E{i}": PresentationCitation(
            document_id=doc.id, document_hash=doc.sha256, publication_id=publication["signature"],
            chunk_id=parts[-1].id,
            spans=[PresentationSpan(block_id=b.id, start=b.start, end=b.end) for b in parts],
        )
        for i, parts in enumerate(blocks, 1)
    }
    if not (evidence := rehydrate_citations(pins, request, store)):
        return None
    figures = [f"{s:f}%" for s in shares]
    if english:
        joined = (
            ", ".join(figures[:-1]) + ", and " + figures[-1]
            if len(figures) > 2 else " and ".join(figures)
        )
        text = (
            f"The FY{year} concentration disclosures do not identify these customers as end users. They report sales to "
            f"{count} direct customers at {joined} of total revenue [E1]. "
            "Direct customers purchase from the issuer and indirect customers purchase through direct "
            "customers [E2]. That purchase path does not establish the final use of those purchases."
        )
        if "E3" in pins:
            text += " The separate discussion of indirect purchasing channels does not identify these customers [E3]."
    else:
        text = (
            f"仅凭 {issuer} FY{year} 年报的客户集中度披露，无法确定这 {count} 家是不是最终用户。"
            f"年报披露它们是直接客户，销售额分别占公司总收入 **{'、'.join(figures)}**[E1]。"
            "直接客户向报告公司采购，间接客户经直接客户采购[E2]。"
            "该分类说明采购路径，所引披露没有逐户给出最终用途。"
        )
        if "E3" in pins:
            text += "年报另行说明间接客户的渠道，未将这些渠道逐户对应到上述客户[E3]。"
    intent = focus.model_copy(update={
        "question": request.question, "fact_years": [year], "metric": "已披露直接客户最终用途",
        "formula": None, "unit": None,
        "history_source_turn_ids": [context.latest_focus_turn_id],
    })
    return finalize(
        request, intent, REASON, text, [{"citation": c, **e} for c, e in evidence.items()],
        pins, context.latest_focus_turn_id, version=VERSION,
        source="src/finrag/agent/customer_disclosure.py", outcome="insufficient_evidence",
        route="published_disclosure",
    )
