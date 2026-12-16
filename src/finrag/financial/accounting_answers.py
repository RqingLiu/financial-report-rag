"""Deliver bounded accounting explanations from already admitted source tables."""

import re
from datetime import date
from decimal import Decimal

from finrag.agent.scope import FACT_YEAR, explicit_fiscal_years
from finrag.answering.cash_flow import NET_CASH, SECTIONS, TITLES, annual_cash_columns, read_amount
from finrag.answering.generation import Answer, Section, validate_sections
from finrag.answering.inventory_bridge import CONSOLIDATED
from finrag.answering.statement_lookup import SCALES, TITLE, UNITS, column_date, statement_series
from finrag.financial.followup import without_issuers

NET_INCOME = re.compile(r"净利润|净收益|\bnet (?:income|profit)\b", re.IGNORECASE)
OPERATING_CASH = re.compile(r"经营(?:活动)?现金(?:流|净额)|经营活动(?:带来|产生|提供)的(?:净)?现金|"
                            r"\b(?:operating cash flow|cash (?:from|provided by) operating activities)\b", re.IGNORECASE)
GROWTH_HEAD = re.compile(
    r"(?:(?:那|这回|这次|本轮)?(?:我)?(?:只|就)?(?:说|看|讲|解释)?\s*(?:一下)?)"
    r"(?:常规|通常|标准|正常)(?:的)?(?:合并)?(?:净利润|净收益)同比(?:增长|增速|增长率)"
    r"|(?:tell me about )?(?:the )?(?:conventional|standard|usual) net income year[- ]over[- ]year "
    r"(?:growth|growth rate)", re.IGNORECASE,
)
BASE_QUESTION = re.compile(
    r"(?:如果)?(?:上年|去年|前一年|上期|基期)(?:是|为)?(?:亏损|亏|负数|负值|零|0)(?:的话|时)?\s*[,，]?\s*"
    r"(?:这(?:个)?(?:比例|同比|增速|增长率))?(?:还|仍)?(?:有|具备|具)(?:可比性|意义)(?:吗|么)?"
    r"|(?:is (?:the )?(?:rate|growth rate|comparison) (?:still )?(?:meaningful|comparable) "
    r"if (?:the )?(?:prior|base) year (?:was|is) (?:a loss|negative|zero))", re.IGNORECASE,
)
CASH_RELATION = re.compile(r"(?:(?:这)?两者|它们|两项)?(?:为什么|为何|怎么)(?:不(?:会)?一样|不同|有差异|有差额)"
                           r"|why (?:are they different|do (?:they|the two) differ)", re.IGNORECASE)
CASH_BOUNDARY = re.compile(r"(?:不(?:用|需要|必|要)(?:再)?(?:算|计算|分析)自由现金流|"
                           r"(?:do not|don't|no need to) calculate (?:free cash flow|fcf))", re.IGNORECASE)
CASH_HEAD = re.compile(r"(?:<profit>\s*(?:和|与|跟|及|and)\s*<cash>|<cash>\s*(?:和|与|跟|及|and)\s*<profit>)"
                       r"\s*(?:(?:是)?(?:两个(?:不同的)?(?:数|数字|指标)|不(?:是同一个|一样))\s*[,，]?\s*(?:对吗|是吗|吗)?"
                       r"|(?:are )?different (?:numbers|figures))", re.IGNORECASE)
INVENTORY_QUESTION = re.compile(
    r"(?:再|请)?(?:用|看|按|根据)(?:存货|库存)(?:附注|注释|明细)(?:核对|分析|拆解)?\s*[,，]?\s*"
    r"(?:增加|增长|增量)(?:主要)?(?:堆在|来自|由|是哪一项)(?:原料|原材料|在制品|成品|、|和|还是|或|及|\s)+"
    r"|(?:which of )?(?:raw materials,? (?:work in process|work in progress),? (?:or |and )?finished goods) "
    r"(?:drove|accounted for) (?:the )?(?:increase|change)(?: in inventory)?", re.IGNORECASE,
)
COMPONENT_NAMES = {
    "原材料": re.compile(r"raw materials(?: and supplies)?"),
    "在制品": re.compile(r"work in (?:process|progress)"),
    "成品": re.compile(r"finished goods"),
}
NET_LABELS = ("net income", "net income (loss)", "net loss", "net (loss) income")
MDNA_UNITS = re.compile(r"\(all tabular amounts in (thousands|millions|billions)(?:, except [^()]+)?\)", re.IGNORECASE)
OPERATING_GROUP = re.compile(r"(?:cash flows? (?:from|provided by|used in) )?operating activities:?", re.IGNORECASE)
WORKING_CAPITAL = re.compile(r"changes in (?:operating )?assets and liabilities(?:,? [^:]+)?:", re.IGNORECASE)
MGMT = re.compile(r"管理层|\b(?:management|md&a)\b", re.IGNORECASE)


def clauses(text):
    return [part.strip(" ,，") for part in re.split(r"[。！？?!；;]+|\.(?=\s|$)", text) if part.strip(" ,，")]


def bound_sources(data, catalog):
    plan = data["plan"]
    intent = (data.get("conversation_resolution") or {}).get("intent") or {}
    companies = plan["companies"]
    if len(companies) != 1 or not CONSOLIDATED.fullmatch(intent.get("business_scope") or ""):
        return None
    company, = companies
    ticker = company["ticker"]
    if intent.get("tickers") != [ticker] or plan.get("excluded_tickers"):
        return None
    years = sorted(set(intent.get("fact_years") or ()))
    if not years or years[-1] not in company["report_years"]:
        return None
    cutoff = date.fromisoformat(plan["as_of"])
    raw = data["inputs"]["original_question"]
    explicit_issuers = catalog.mentions(catalog.issuer_text(raw, cutoff))
    if explicit_issuers and explicit_issuers != {ticker}:
        return None
    allowed = (data["inputs"].get("confirmed_context") or {}).get("report_document_id")
    candidates = []
    for item in data["runtime_evidence"]:
        if ((doc := catalog.by_id.get(item["document_id"])) and doc.ticker == ticker
            and doc.fiscal_year == years[-1] and doc.filed_at <= str(cutoff) and doc.form in {"10-K", "10-K/A"}
            and (allowed is None or doc.id == allowed)):
            candidates.append((doc, item))
    return intent, years, candidates


def unique_amounts(candidates, parser):
    results = [(value, entry["citation"]) for doc, entry in candidates if (value := parser(entry["text"], doc))]
    if results and len({value for value, _ in results}) == 1:
        return results[0]
    return None


def negative_base_series(text, doc):
    lines = text.splitlines()
    if not any(TITLE.fullmatch(line.strip()) for line in lines):
        return None
    notes = {line.strip() for line in lines if UNITS.fullmatch(line.strip())}
    if len(notes) != 1:
        return None
    series = statement_series(text, doc.period_end, NET_LABELS, unit_note=next(iter(notes)))
    if not series:
        return None
    values, scale, _, _ = series
    order = sorted(values, reverse=True)
    if len(order) < 2 or not 350 <= (order[0] - order[1]).days <= 380:
        return None
    named_usd = series[2]
    unit = f"{scale}美元" if named_usd else f"{scale}（原表以 $ 列示）"
    return values[order[0]], values[order[1]], unit


def growth_explanation(question, intent, years, candidates):
    parts = clauses(question)
    if (len(parts) != 2 or not NET_INCOME.search(parts[0]) or not GROWTH_HEAD.fullmatch(parts[0])
        or not BASE_QUESTION.fullmatch(parts[1]) or MGMT.search(question)
        or intent.get("metric") != "net_income" or intent.get("formula") != "yoy"
        or not intent.get("history_source_turn_ids") or len(years) != 2 or years[1] != years[0] + 1
        or not (amounts := unique_amounts(candidates, negative_base_series))):
        return None
    (current, previous, unit), cite = amounts
    if previous > 0:
        return None
    prior, year = years
    why = ("上年基数为零，常规同比没有定义" if previous == 0 else
           "上年基数为负，有金额变化时，常规同比的符号会反转变化方向，不能用来做常规增速比较")
    text = (
        f"FY{year} 的净利润为 {current:,f}，FY{prior} 为 {previous:,f}，单位为{unit}[{cite}]。"
        f"{why}。按金额比较，净利润变动为 **{current - previous:+,f}**[{cite}]。"
    )
    return "conventional_yoy_nonpositive_base", text, cite


def operating_bridge(text, doc):
    lines = text.splitlines()
    heading = next((i for i, line in enumerate(lines) if line.strip().casefold() in TITLES), None)
    if heading is None:
        return None
    remaining = [line for line in lines[heading + 1:] if line.strip()]
    if not remaining or not (units := UNITS.fullmatch(remaining[0].strip())):
        return None
    rows = [[part.strip() for part in line.split("|")] for line in remaining[1:]]
    if not (columns := annual_cash_columns(rows, doc.period_end)):
        return None
    dates, slot, start = columns
    if start + 1 >= len(rows) or not OPERATING_GROUP.fullmatch(rows[start][0]):
        return None
    net = rows[start + 1]
    if net[0].casefold() not in NET_LABELS or (not units[2] and "$" not in net):
        return None
    profit = read_amount(net, dates, slot)
    if profit is None:
        return None
    operating = before_working_capital = None
    adjustments, labels = [], set()
    noncash_examples = []
    for row in rows[start + 2:]:
        label = " ".join(row[0].casefold().split())
        if label == "adjustments:" or not any(row):
            continue
        if WORKING_CAPITAL.fullmatch(label):
            if before_working_capital is not None:
                return None
            before_working_capital = sum(adjustments)
            continue
        if (match := NET_CASH.fullmatch(label)) and match[1] == "operating" and not match[2]:
            operating = read_amount(row, dates, slot)
            break
        if label in labels or SECTIONS.fullmatch(label) or (value := read_amount(row, dates, slot)) is None:
            return None
        labels.add(label)
        adjustments.append(value)
        if before_working_capital is None:
            if "depreciation" in label:
                noncash_examples.append(("折旧", value))
            elif "stock-based compensation" in label or "share-based compensation" in label:
                noncash_examples.append(("股份支付", value))
    if (operating is None or before_working_capital is None or not noncash_examples
        or not adjustments or profit + sum(adjustments) != operating):
        return None
    scale = SCALES[units[1].casefold()]
    unit = f"{scale}美元" if units[2] else f"{scale}（原表以 $ 列示）"
    return profit, operating, before_working_capital, tuple(noncash_examples), unit


def cash_explanation(question, years, candidates):
    parts = clauses(question)
    if len(years) != 1 or len(parts) not in {2, 3} or MGMT.search(question):
        return None
    if len(parts) == 3 and not CASH_BOUNDARY.fullmatch(parts.pop()):
        return None
    first, second = parts
    head = NET_INCOME.sub("<profit>", OPERATING_CASH.sub("<cash>", first))
    if (not CASH_HEAD.fullmatch(head)
        or not CASH_RELATION.fullmatch(re.sub(r"年报(?:上|里)?\s*[,，]?|(?:in the )?annual report\s*[,，]?", "",
                                             FACT_YEAR.sub("", second), flags=re.IGNORECASE).strip(" ,，"))
        or not (amounts := unique_amounts(candidates, operating_bridge))):
        return None
    (net, operating, pre_working_capital, examples, unit), cite = amounts
    year, = years
    delta = operating - net
    examples_text = "、".join(f"{label} {value:+,f}" for label, value in examples)
    equal = "本财年两项金额恰好相同。" if delta == 0 else ""
    reading = (
        f"{equal}FY{year} 净利润为 **{net:,f}**，经营活动现金净额为 **{operating:,f}**，单位为{unit}[{cite}]。"
    )
    bridge = (f"经营现金流从净利润出发，先计入非现金等调节 {pre_working_capital:+,f}"
              f"（例如{examples_text}），再计入经营资产负债变化 {delta - pre_working_capital:+,f}，"
              f"合计调节 **{delta:+,f}**[{cite}]。")
    return "operating_cash_bridge", reading + bridge, cite


def inventory_components(text, doc):
    lines = text.splitlines()
    if not any(re.search(r"^note\s+[\d.]+\s+inventories\s*$", line.strip(), re.IGNORECASE) for line in lines):
        return None
    units = {match[1].casefold() for line in lines if (match := MDNA_UNITS.fullmatch(line.strip()))}
    headings = [i for i, line in enumerate(lines) if re.match(r"\s*as of\s*\|", line, re.IGNORECASE)]
    if len(units) != 1 or len(headings) != 1:
        return None
    start, = headings
    scale, = units
    dates = [column_date(part) for part in lines[start].split("|")[1:] if part.strip()]
    expected = column_date(doc.period_end)
    if (len(dates) != 2 or None in dates or not expected or dates[0] != expected
        or not 350 <= (dates[0] - dates[1]).days <= 380):
        return None
    rows = [[part.strip() for part in line.split("|")] for line in lines[start + 1:] if "|" in line][:4]
    if (len(rows) != 4 or "$" not in rows[-1][1:]
        or rows[-1][0].casefold() not in {"", "total", "total inventories", "inventories"}):
        return None
    components = {}
    for row in rows[:3]:
        label = next((name for name, matcher in COMPONENT_NAMES.items() if matcher.fullmatch(row[0].casefold())), None)
        current, past = (read_amount(row, dates, i) for i in range(2))
        if label is None or label in components or None in {current, past} or min(current, past) < 0:
            return None
        components[label] = current, past
    totals = tuple(read_amount(rows[-1], dates, i) for i in range(2))
    if totals != tuple(sum(values[i] for values in components.values()) for i in range(2)):
        return None
    return tuple(components.items()), totals, tuple(day.isoformat() for day in dates), scale


def inventory_explanation(question, years, needs, candidates):
    if len(needs) != 1 or len(years) != 2 or years[1] != years[0] + 1:
        return None
    need, = needs
    quote = need["source_quote"].strip().rstrip("？?。")
    if quote not in question or not INVENTORY_QUESTION.fullmatch(quote):
        return None
    if not (source := unique_amounts(candidates, inventory_components)):
        return None
    (components, (current, past), periods, scale), cite = source
    delta = current - past
    if delta <= 0:  # The task asks for drivers of an actual increase.
        return None
    changes = [(name, after - before) for name, (after, before) in components]
    largest = max(value for _, value in changes)
    leaders = "、".join(name for name, value in changes if value == largest)
    amounts = "、".join(f"{name} {value:+,f}" for name, value in changes)
    text = (f"增量主要来自**{leaders}**[{cite}]。"
            f"附注列示各项变动为 {amounts}，单位为{SCALES[scale]}（原表以 $ 列示）[{cite}]。")
    return "inventory_component_bridge", text, cite, {
        "source_totals": [str(current), str(past)], "period_ends": periods, "source_scale": scale,
    }


def inventory_totals_match(check, receipt, evidence):
    """Require the Note's totals to agree with the independently verified Data operands."""
    operands = sorted(
        (item for row in receipt.values for item in row.operands if item.metric == "inventory"),
        key=lambda item: item.fact_fy, reverse=True,
    )
    source = next((item["document_id"] for item in evidence if item["citation"] == check["citation"]), None)
    scale = ("thousands", "millions", "billions").index(check["source_scale"]) * 3 + 3
    return (
        len(operands) == 2 and operands[0].document_id == source
        and operands[0].ticker == operands[1].ticker and operands[0].currency == operands[1].currency
        and [item.fact_fy for item in reversed(operands)] == check["fact_years"]
        and tuple(item.end.isoformat() for item in operands) == tuple(check["period_ends"])
        and [item.value for item in operands] == [Decimal(amount).scaleb(scale) for amount in check["source_totals"]]
    )


def verified_accounting_answer(data, catalog, *, explanation_only=False):
    """Use verified arithmetic only when the whole scoped accounting request is covered."""
    inputs = data["inputs"]
    question = inputs["original_question"].strip()
    if (inputs.get("reading_context") or "").strip():
        return None
    if not explanation_only and not NET_INCOME.search(question):
        return None
    if not (bound := bound_sources(data, catalog)):
        return None
    intent, years, candidates = bound
    needs = data["plan"]["needs"]
    stated = explicit_fiscal_years(question)
    if stated and not stated <= set(years):
        return None
    if explanation_only:
        result = inventory_explanation(question, years, needs, candidates) if intent.get("metric") == "inventory" else None
    else:
        cash_question = without_issuers(question, catalog, date.fromisoformat(data["plan"]["as_of"])).strip()
        result = growth_explanation(question, intent, years, candidates) or cash_explanation(cash_question, years, candidates)
    if not result or not all(need["source_quote"] in question for need in needs):
        return None
    decision, text, cite, *details = result
    # The three checks return a single reconciled answer covering the relevant need IDs.
    answer = Answer(sections=[Section(need_id=need["id"], status="supported", answer=text,
                                      citations=[cite], missing_evidence=[]) for need in needs])
    validate_sections(answer, data["plan"], data["runtime_evidence"])
    return {
        "answer": text, "structured_answer": answer.model_dump(), "model_called": False,
        "prompt_version": "verified-accounting-explanations-v1",
        "structural_validation": "verified filed rows, fiscal periods, and arithmetic",
        "accounting_check": {"decision": decision, "citation": cite, "fact_years": years, **(details[0] if details else {})},
        "source": "src/finrag/financial/accounting_answers.py",
    }
