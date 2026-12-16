"""Bound a narrow aggregation follow-up to previously named business lines."""

import re
from dataclasses import dataclass

from finrag.agent.planner import CompanyScope, Need, Plan, Task, TemporalScope
from finrag.agent.state import ResolvedIntent

METRICS = {
    "经营利润": ("经营利润", "operating income"),
    "营业利润": ("经营利润", "operating income"),
    "operating income": ("经营利润", "operating income"),
    "operating profit": ("经营利润", "operating income"),
    "净收入": ("收入", "net revenue"),
    "收入": ("收入", "net revenue"),
    "营收": ("收入", "net revenue"),
    "revenue": ("收入", "net revenue"),
    "毛利润": ("毛利润", "gross profit"),
    "毛利": ("毛利润", "gross profit"),
    "gross profit": ("毛利润", "gross profit"),
}
METRIC_PATTERN = "|".join(re.escape(key) for key in sorted(METRICS, key=len, reverse=True))
AGGREGATE = re.compile(
    rf"(?:(?:我)?(?:刚|之前|先前)(?:说错了|理解错了)[，,。\s]*)?"
    rf"(?:(?:不拆|不用分别列|不要分开)[，,。\s]*)?"
    rf"(?:请\s*)?(?:改看|改成|看|给我|算|只看)?\s*"
    rf"(?:(?:这|那)(?P<count>[两二三四])块(?:业务)?\s*)?"
    rf"(?:合在一起|合起来|加在一起|加总|合计|一起算)(?:的)?\s*"
    rf"(?P<metric>{METRIC_PATTERN})(?:是多少|多少|呢|就好)?[。！？.!?]?",
    re.IGNORECASE,
)
AGGREGATE_ENGLISH = re.compile(
    rf"(?:please\s+)?(?:give(?:\s+me)?|show(?:\s+me)?|calculate)\s+"
    rf"(?:the\s+)?(?:combined|aggregate)\s+(?P<metric>{METRIC_PATTERN})\s+"
    rf"(?:of|for)\s+(?:those|these|the)\s+(?P<count>two|three|four)\s+"
    rf"(?:businesses|segments|divisions)[.?!]?",
    re.IGNORECASE,
)
SAME_SCOPE_CHANGE = re.compile(
    r"(?:(?:那|再|然后)[，,\s]*)?"
    r"(?:跟|和|与|相比于)(?:前一年|上一年|上个财年)(?:也)?"
    r"(?:用|按)(?:同一个|同一|相同)(?:统计)?口径(?:差|相差|变化了?)多少[？?。]?"
    r"|(?:what(?:'s| is)\s+the\s+)?(?:difference|change)\s+"
    r"(?:from|versus|vs\.?)\s+(?:the\s+)?(?:previous|prior)\s+(?:fiscal\s+)?year"
    r"\s+(?:on|using)\s+the\s+same\s+(?:basis|scope)[?.!]?",
    re.IGNORECASE,
)
SCOPE_SUFFIX = re.compile(
    r"(?:\s*(?:(?:两|二|三|四|2|3|4)个)?(?:报告)?(?:分部|业务|产品线))$"
    r"|(?:\s+(?:(?:two|three|four)\s+)?(?:operating\s+|business\s+)?(?:segments|businesses|divisions))$",
    re.IGNORECASE,
)
DISPLAY_SUFFIX = re.compile(
    r"(?:\s*[,，]\s*(?:分别(?:列示|列出|披露|展示)|逐项(?:列出|列示)|reported separately|listed separately))$",
    re.IGNORECASE,
)
TRAILING_DESCRIPTION = re.compile(
    r"\s*[（(](?:reported separately|listed separately|"
    r"separate (?:segment |business )?(?:revenue|sales|disclosure)|分别(?:列示|披露))[）)]\s*$",
    re.IGNORECASE,
)
PART_SEPARATOR = re.compile(r"\s*(?:[与和及、＋+]|\band\b|(?<!\w)&|&(?!\w))\s*", re.IGNORECASE)
LEGACY_SEPARATOR = re.compile(PART_SEPARATOR.pattern + r"|[;,；，/]", re.IGNORECASE)
NEGATION = re.compile(
    r"不要|排除|不含|不包括|去掉|\b(?:without|exclude|excluding|except)\b", re.IGNORECASE
)
GROUP_COUNTS = {"两": 2, "二": 2, "三": 3, "四": 4, "two": 2, "three": 3, "four": 4}


@dataclass(frozen=True)
class GroupPlan:
    intent: ResolvedIntent
    plan: Plan
    parts: tuple[str, ...]
    operation: str


def legacy_members(label):
    """Compatibility for stored labels. Never authorize reuse from a label alone."""
    scope = DISPLAY_SUFFIX.sub("", TRAILING_DESCRIPTION.sub("", (label or "").strip()))
    return tuple(p.strip() for p in LEGACY_SEPARATOR.split(SCOPE_SUFFIX.sub("", scope).strip()))


def named_parts(focus, history, ticker):
    parts = tuple(focus.business_members) or legacy_members(focus.business_scope)
    if focus.tickers != [ticker] or not 2 <= len(parts) <= 4 or len({p.casefold() for p in parts}) != len(parts):
        return (), None
    if len(" + ".join(parts)) > 200 or NEGATION.search(focus.business_scope or ""):
        return (), None
    if any(not p or len(p) > 60 or p.casefold() == ticker.casefold() or NEGATION.search(p) for p in parts):
        return (), None
    # A real user must have named the group together. In particular a slash in
    # the label of a single product cannot authorize a sum of two products.
    separator = rf"(?:{PART_SEPARATOR.pattern}|\s*[,，]\s*(?:and\b\s*)?)"
    pattern = r"(?<![A-Za-z0-9_])" + separator.join(map(re.escape, parts)) + r"(?![A-Za-z0-9_])"
    for turn in reversed(history):
        if not NEGATION.search(turn.question) and re.search(pattern, turn.question, re.IGNORECASE):
            return parts, turn
    return (), None


def bind_members(intent, history):
    """Persist only groups grounded in an authorized user turn, never generated prose."""
    if len(intent.tickers) != 1:
        return intent.model_copy(update={"business_members": []})
    if intent.business_members and intent.business_scope:
        label = intent.business_scope.casefold()
        members = tuple(name.casefold() for name in intent.business_members)
        if label != " + ".join(members) and legacy_members(label) != members:
            return intent.model_copy(update={"business_members": []})
    parts, _ = named_parts(intent, history, intent.tickers[0])
    if not parts:
        return intent.model_copy(update={"business_members": []})
    return intent.model_copy(update={"business_members": list(parts), "business_scope": " + ".join(parts)})


def propose_group_plan(request, context, catalog):
    raw = request.question.strip()
    operation = AGGREGATE.fullmatch(raw) or AGGREGATE_ENGLISH.fullmatch(raw)
    change = SAME_SCOPE_CHANGE.fullmatch(raw) if not operation else None
    focus = context.latest_focus
    if (
        not (operation or change)
        or not focus
        or not context.recent_users
        or context.recent_users[-1].turn_id != context.latest_focus_turn_id
        or context.pending_clarification
        or context.comparison_status != "inactive"
        or len(focus.tickers) != 1
        or len(focus.fact_years) != 1
    ):
        return None
    ticker = focus.tickers[0]
    parts, named_turn = named_parts(focus, context.recent_users, ticker)
    if not parts:
        return None
    # An ordinary named business list has no established aggregate basis yet.
    if (
        operation
        and operation["count"]
        and GROUP_COUNTS[operation["count"].casefold()] != len(parts)
    ):
        return None
    previous = context.recent_users[-1].question.strip()
    if change and (
        focus.business_scope != " + ".join(parts)
        or not (AGGREGATE.fullmatch(previous) or AGGREGATE_ENGLISH.fullmatch(previous))
    ):
        return None
    metric = operation["metric"] if operation else (focus.metric or "")
    canonical = METRICS.get(metric.casefold())
    if canonical is None:
        return None
    chinese_metric, english_metric = canonical
    year = focus.fact_years[0]
    eligible = {
        f.id
        for f in catalog.filings
        if f.ticker == ticker and f.fiscal_year == year and f.filed_at <= str(request.as_of)
    }
    if (
        (change and year <= 1900)
        or not eligible
        or (context.prior_report_ids and not eligible.intersection(context.prior_report_ids))
    ):
        return None
    group = " + ".join(parts)
    company = CompanyScope(ticker=ticker, source_mention=ticker, report_years=[year])
    years = [year, year - 1] if change else [year]
    period = " and ".join(f"FY{value}" for value in years)
    description = (
        f"{ticker} {group} aggregate business group {english_metric}, {period}. "
        "Use the group's reported line if available, otherwise use comparable component rows "
        "only when additive and jointly supported. Exclude issuer-wide totals."
    )
    if change:
        description += " Report current-year minus prior-year on the same group presentation."
    intent = ResolvedIntent(
        question=description,
        metric=chinese_metric,
        business_scope=group, business_members=list(parts),
        tickers=[ticker],
        fact_years=years,
        formula="current group amount minus prior group amount" if change else None,
        history_source_turn_ids=list(
            dict.fromkeys([named_turn.turn_id, context.latest_focus_turn_id])
        ),
    )
    plan = Plan(
        action="retrieve",
        as_of=request.as_of,
        companies=[company],
        period_basis="fact_fy",
        needs=[Need(id="n1", description=description, source_quote=raw)],
        tasks=[
            Task(
                id="t1",
                need_ids=["n1"],
                tickers=[ticker],
                dense_queries=[
                    f"{ticker} {group} segment {english_metric} {period} financial results",
                    f"{group} segment reporting {english_metric} comparable group and prior-year presentation",
                ],
                keywords=[*parts, english_metric, "segment results"],
            )
        ],
        temporal_scope=TemporalScope(
            source="reading_context",
            source_quote=context.recent_users[-1].question[:700],
            analysis_period=period,
            rationale="Inherit the delivered focal fiscal year and check its comparative column.",
        ),
        period_interpretation="Named business group in the same segment presentation.",
    )
    return GroupPlan(intent, plan, parts, "prior_year_change" if change else "aggregate")
