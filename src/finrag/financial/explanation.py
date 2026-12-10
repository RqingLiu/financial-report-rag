"""The Supervisor's trusted handoff for a delivered amount and a filing explanation."""

import re
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from finrag.agent.planner import (
    CompanyScope,
    Need,
    Plan,
    PlanRejected,
    Task,
    TemporalScope,
    validate_plan,
)
from finrag.agent.scope import FACT_YEAR, alias_spans
from finrag.answering.statement_lookup import METRICS, TITLE, UNITS, statement_series
from finrag.financial.tools import LABELS

PROMPT_VERSION = "financial-explanation-v5"
GUIDANCE = """
本轮只交付计划中各公司的财报解释。逐条说明管理层披露的驱动因素，每个独立句子附对应公司的引用。
用户所问的财务数值由财务工具负责，无需复述、计算、验证或列出额外的报表金额。
保留理解原因所必需的已披露量化依据。仅将用户所问却缺证据的解释标为 partial/missing，
不要把用户未要求的量化拆分、其他指标或范围说明写进答案。缺项放在 missing_evidence 字段。
直接陈述有引用的关键驱动和必要的范围限制。省略无引用的过渡句、重复结语和未被询问的附带细节。
用户只问变化原因时，归纳已获证的主要因素。完整数字桥接、逐项量化和不同 filing 的差异需要明确询问才算缺项。
如管理层只解释收入、毛利率、费用或税项，用这些科目描述对应归因。把净利润整体变化写成报表比较或你的归纳。
用已给的合并报表说明能核对的影响方向，将这类报表对比与管理层原文归因分开。
解释与前期的变化时，先说明用户所问指标的变化方向，再解释报告披露的相关因素。
若管理层解释的是利润率等相关指标，须与利润金额等用户原问的指标分开说。
"""

# Keep additional explicit requests on the regular planner path. A compound
# explanation alone can contain commas or multiple qualitative drivers.
COMPOUND = re.compile(
    r"(?:[；;。？！?!\n].+|\.\s+[a-z])"
    r"|(?:请|并|还要?|再|另外|同时|然后)\s*(?:计算|列出|量化|给出|提供|对比|比较|查找|告诉|估算|预测)"
    r"|(?:是多少|分别多少|占比多少|量化|拆分金额)|\b(?:calculate|quantify|how much|how many)\b"
    r"|\band\s+(?:give|list|provide|estimate|compare|show|calculate)\b",
    re.IGNORECASE,
)
DISCLOSURE = re.compile(
    r"(?:并|再|另外|另|也)?\s*(?:请\s*)?(?:解释|说明|概述|总结|梳理)\s*(?:一下\s*)?"
    r"(?:该|这份|上述)?年报(?:里|中|所)?(?:披露|描述|提到|列出)(?:的|了)?\s*(?P<zh>[^。！？?!;；，,\n]+)"
    r"|(?:and |also |please )?(?:summarize|outline|explain|describe) (?:the )?"
    r"(?P<en>[^.?!;,\n]+?) (?:as )?(?:disclosed|discussed|described) in "
    r"(?:the |its |their )?annual report(?:s)?",
    re.IGNORECASE,
)
RESULT_DEPENDENCY = re.compile(
    r"其中|据此|以上结果|(?:这个|该|上述)(?:数|指标|差额|结果|增幅|降幅)"
    r"|解释.{0,12}变化"
    r"|原因|归因|为何|驱动因素|(?:最(?:高|低|大|小)|排名|排序)"
    r"|\b(?:those results|this (?:change|increase|decline)|(?:highest|lowest|largest|smallest)|"
    r"rank(?:ed|ing)?|why|drivers?|causes?|depending on)\b",
    re.IGNORECASE,
)
CITATION = re.compile(r"\[(E\d+)\]")
SENTENCES = re.compile(r"(?<=[。！？；;!?])\s*|(?<=\.)\s+|\n+")
NUMBER = re.compile(
    r"(?<![A-Za-z0-9_.,])(?P<amount>[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"(?!\d|[.,]\d)(?:\s*(?P<scale>万亿|百万|千万|十亿|亿元|亿|万元|万|千|"
    r"trillion\b|billion\b|million\b|thousand\b|tn\b|bn\b|mn\b|[kmbt]\b))?"
    r"(?:\s*(?P<rate>[%％]|个百分点))?",
    re.IGNORECASE,
)
SCALE = {
    "千": 3, "thousand": 3, "k": 3, "万": 4, "万元": 4, "百万": 6, "million": 6, "mn": 6, "m": 6,
    "千万": 7, "亿": 8, "亿元": 8, "十亿": 9, "billion": 9, "bn": 9, "b": 9,
    "万亿": 12, "trillion": 12, "tn": 12, "t": 12,
}


@dataclass(frozen=True)
class ExplanationHandoff:
    plan: Plan
    documents: dict[str, frozenset[str]]
    amounts: dict[str, tuple[tuple[Decimal, str], ...]]
    metric: str | None = None

    def trace(self):
        return {
            "numeric_owner": "data", "research_owner": "filing_explanation",
            "required": {need: sorted(docs) for need, docs in self.documents.items()},
        }


def delivered_amounts(tool, receipt, *, complete=True):
    targets = {(target.ticker, target.year) for target in tool.targets}
    delivered = defaultdict(list)
    covered = set()
    for value in receipt.values:
        identities = {(fact.ticker, fact.fact_fy) for fact in value.operands}
        issuers = {ticker for ticker, _ in identities}
        if len(issuers) != 1 or identities & covered:
            return None
        ticker, = issuers
        covered.update(identities)
        delivered[ticker].append((value.value, value.unit))
    if not covered <= targets or (complete and targets != covered):
        return None
    return delivered


def prepare_explanation(request, catalog, config, tool, receipt, quote, report_ids=()):
    """Bind one scope per issuer after its requested financial amount is verified."""
    if receipt.error_code or receipt.missing or not (delivered := delivered_amounts(tool, receipt)):
        return None
    handoff = filing_plan(request, catalog, config, tool, quote, report_ids)
    return bind_explanation_amounts(handoff, delivered) if handoff else None


def prepare_independent_disclosure(request, catalog, config, tool, quote, report_ids=()):
    match = DISCLOSURE.fullmatch(quote.strip().rstrip("。！？.!?"))
    if not match:
        return None
    topic = (match["zh"] or match["en"]).strip()
    issuers = {t.ticker for t in tool.targets}
    named = catalog.mentions(catalog.issuer_text(topic, request.as_of))
    if (
        len(topic) < 3 or RESULT_DEPENDENCY.search(topic)
        or len(issuers) != len(tool.targets) or (named and named != issuers)
    ):
        return None
    return filing_plan(request, catalog, config, tool, quote, report_ids, topic=topic)


def bind_explanation_amounts(handoff, delivered):
    amounts = {
        need: tuple(dict.fromkeys(
            value for task in handoff.plan.tasks if need in task.need_ids
            for ticker in task.tickers for value in delivered.get(ticker, ())
        )) for need in handoff.documents
    }
    return ExplanationHandoff(handoff.plan, handoff.documents, amounts, handoff.metric)


def filing_plan(request, catalog, config, tool, quote, report_ids, *, topic=None):
    if (
        len(quote) > 600 or COMPOUND.search(quote.strip()) or FACT_YEAR.search(quote)
        or request.reading_context.strip()
    ):
        return None
    targets = {(t.ticker, t.year) for t in tool.targets}
    issuer_text = catalog.issuer_text(request.question, request.as_of)
    mentions = {}
    for start, end, *_ in alias_spans(issuer_text, catalog.companies):
        text = request.question[start:end]
        matches = catalog.mentions(text)
        if len(matches) == 1:
            ticker, = matches
            mentions.setdefault(ticker, text)
    metric = tool.metric or tool.operation
    label = LABELS[metric]
    # Financial statements are in English. Include the original explanation scope
    # for semantic retrieval, while FTS uses the reporting language.
    english = metric.replace("_", " ")
    companies, needs, tasks, documents, amounts = [], [], [], {}, {}
    for index, ticker in enumerate(sorted({issuer for issuer, _ in targets}), 1):
        if ticker not in mentions:
            return None
        years = sorted(year for issuer, year in targets if issuer == ticker)
        timeframe = " / ".join(f"FY{year}" for year in years)
        company = CompanyScope(ticker=ticker, source_mention=mentions[ticker], report_years=years)
        docs = frozenset(catalog.documents(company, request.as_of))
        if not docs or (report_ids and docs - set(report_ids)):
            return None
        need_id = f"n{index}"
        companies.append(company)
        needs.append(Need(
            id=need_id, description=f"{ticker} {timeframe} 财报披露：{topic}" if topic
            else f"{ticker} {timeframe} {label}的财报解释：{quote}",
            source_quote=quote,
        ))
        query = f"{ticker} {timeframe} annual report disclosure: {topic}" if topic else (
            f"{ticker} {timeframe} management discussion and analysis: "
            f"explanation and drivers of changes in {english}. {quote}"
        )
        tasks.append(Task(
            id=f"t{index}", need_ids=[need_id], tickers=[ticker], dense_queries=[query],
            keywords=[topic, "annual report"] if topic else [english, "management discussion", "drivers of change"],
        ))
        documents[need_id] = docs
        amounts[need_id] = ()
    scope = "、".join(f"{ticker} FY{year}" for ticker, year in sorted(targets))
    year_mention = FACT_YEAR.search(request.question)
    if year_mention is None:
        return None
    rationale = (
        "独立披露任务沿用本轮已明确的发行人和财年。"
        if topic else "采用本轮已明确且财务工具已核实的发行人和财年。"
    )
    plan = Plan(
        action="retrieve", as_of=request.as_of, companies=companies,
        excluded_tickers=(request.confirmed_context or {}).get("excluded_tickers", []),
        period_basis="report_fy", needs=needs, tasks=tasks, period_interpretation=rationale,
        temporal_scope=TemporalScope(
            analysis_period=scope, source="user_question", source_quote=year_mention[0], rationale=rationale,
        ),
    )
    try:
        validate_plan(plan, request, catalog, config, require_temporal_scope=True)
    except PlanRejected:
        return None
    return ExplanationHandoff(
        plan, documents, amounts, tool.metric if topic is None and tool.operation == "lookup" else None,
    )


def repeats_amount(sentence, amounts):
    for match in NUMBER.finditer(sentence):
        number = match["amount"].replace(",", "").replace("−", "-")
        scale = SCALE.get((match["scale"] or "").casefold(), 0)
        is_percentage = bool(match["rate"])
        # An unqualified four-digit integer can be a fiscal year. The model
        # receives no receipt amounts and should cite explanatory figures.
        if not scale and not is_percentage and "," not in match["amount"] and number.isdecimal() and len(number) == 4:
            continue
        value = Decimal(number).scaleb(scale)
        for owned, unit in amounts:
            if is_percentage != (unit == "%"):
                continue
            if value == owned or (is_percentage and value == Decimal(f"{owned:.2f}")):
                return True
    return False


def verified_comparison(handoff, need_id, drafted, evidence, *, amount_comparison_verified=False):
    """Recover narrowly scoped annual comparisons directly from admitted statement rows."""
    if handoff.metric not in {"net_income", "gross_profit"}:
        return None
    if amount_comparison_verified and handoff.metric == "gross_profit":
        return None
    task = next(t for t in handoff.plan.tasks if need_id in t.need_ids)
    company = next(c for c in handoff.plan.companies if c.ticker in task.tickers)
    owned = handoff.amounts[need_id]
    if len(company.report_years) != 1 or len(owned) != 1 or owned[0][1] != "USD":
        return None
    metric_name = "净利润" if handoff.metric == "net_income" else "毛利润"
    matches = {}
    for item in evidence:
        if item["document_id"] not in handoff.documents[need_id] or item.get("fiscal_year") != company.report_years[0]:
            continue
        text = item.get("text", "")
        if not any(TITLE.fullmatch(line.strip()) for line in text.splitlines()):
            continue
        unit_notes = {
            line.strip().strip("|").strip().casefold()
            for line in text.splitlines()
            if UNITS.fullmatch(line.strip().strip("|").strip())
        }
        if len(unit_notes) > 1:
            continue
        unit = next(iter(unit_notes), None)
        line = statement_series(text, item["period_end"], METRICS[metric_name][1], unit_note=unit)
        if line is None:
            continue
        values, scale, _, _ = line
        dates = sorted(values, reverse=True)
        if len(dates) < 2 or not 350 <= (dates[0] - dates[1]).days <= 380:
            continue
        current, previous = dates[:2]
        if values[current].scaleb(SCALE[scale]) != owned[0][0]:
            continue
        facts = []
        if handoff.metric == "gross_profit" and not re.search(r"毛利(?:金额|额)(?:.{0,12})(?:升|降|增|减|持平)", drafted):
            direction = "增加" if values[current] > values[previous] else "减少" if values[current] < values[previous] else "持平"
            facts.append(f"毛利额较上一财年{direction}")
        if handoff.metric == "net_income" and not re.search(r"所得税|税费|所得税收益|income tax", drafted, re.IGNORECASE):
            tax = statement_series(
                text, item["period_end"], ("income tax provision (benefit)", "provision for income taxes"),
                unit_note=unit,
            )
            if tax and tax[1] == scale and current in tax[0] and previous in tax[0]:
                now, before = tax[0][current], tax[0][previous]
                if before > 0 > now:
                    facts.append("所得税由上年的费用变为本年的税项收益")
                elif now > 0 > before:
                    facts.append("所得税由上年的税项收益变为本年的费用")
        if facts:
            matches.setdefault(tuple(facts), item["citation"])
    if len(matches) != 1:
        return None
    facts, = matches
    citation = matches[facts]
    return f"同一合并利润表的年度比较显示，{'；'.join(facts)}[{citation}]。"


def review_explanation(handoff, generation, evidence, *, amount_comparison_verified=False):
    """Accept cited explanation sentences by required need and filing scope."""
    draft = generation.get("structured_answer", {})
    sources = {e["citation"]: e["document_id"] for e in evidence}
    sections = {part["need_id"]: part for part in draft.get("sections", [])}
    accepted, missing, statements = {}, [], []
    repeated, invalid_citations = 0, 0
    comparisons = {}
    conflicting_needs = []
    ignored_gaps = sum(len(part.get("missing_evidence") or []) for part in sections.values())
    for need_id, docs in handoff.documents.items():
        part = sections.get(need_id, {})
        kept = []
        unbound = False
        if part.get("status") in {"supported", "partial"}:
            for sentence in SENTENCES.split(part["answer"].strip()):
                if not sentence:
                    continue
                if repeats_amount(sentence, handoff.amounts[need_id]):
                    repeated += 1
                    continue
                ids = set(CITATION.findall(sentence))
                if not ids or any(sources.get(citation) not in docs for citation in ids):
                    invalid_citations += 1
                    # An uncited aside is withheld. A wrong-source claim still marks a scope error.
                    unbound |= bool(ids)
                    continue
                kept.append(sentence)
        # The supported comparison is separately labeled and does not make an
        # incomplete management explanation pass the delivery check.
        has_draft = bool(kept)
        if comparison := verified_comparison(
            handoff, need_id, "".join(kept), evidence, amount_comparison_verified=amount_comparison_verified,
        ):
            comparisons[need_id] = comparison
            kept.insert(0, comparison)
        if kept:
            accepted[need_id] = "".join(kept) if any("。" in s for s in kept) else " ".join(kept)
            statements.extend(kept)
        if not has_draft or unbound or part.get("status") != "supported":
            missing.append(need_id)
        if unbound:
            conflicting_needs.append(need_id)
    return accepted, missing, statements, {
        "accepted": list(accepted), "missing": missing, "discarded_data_value_sentences": repeated,
        "discarded_unbound_sentences": invalid_citations, "discarded_gap_entries": ignored_gaps,
        "discarded_out_of_contract_sections": len(sections.keys() - handoff.documents.keys()),
        "citation_scope_conflicts": conflicting_needs,
        **({"verified_comparisons": comparisons} if comparisons else {}),
    }
