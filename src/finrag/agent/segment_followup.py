"""Preserve a source-identified business when a user asks about its margin next."""

import re

from finrag.agent.planner import EXCLUDE, CompanyScope, Need, Plan, Task, TemporalScope
from finrag.agent.state import ResolvedIntent

MARGIN_FOLLOWUP = re.compile(
    r"(?:(?:那|那么|所以)[，,\s]*)?(?:利润率|盈利率)(?:也|有|是不是)?"
    r"(?:跟着|同步|同比)?(?:涨了|上升了?|提高了?|变高了?|下降了?|变化了?)(?:吗|没有)?[？?。]?"
    r"|(?:and\s+)?(?:did|has)\s+(?:the\s+)?(?:profit\s+)?margin\s+"
    r"(?:(?:also|likewise)\s+)?(?:rise|increase|improve|go up|fall|decline|change)"
    r"(?:\s+(?:as well|too))?[?.]?",
    re.IGNORECASE,
)
REVENUE_METRIC = re.compile(r"收入|营收|销售额|\b(?:revenue|sales)\b", re.IGNORECASE)
OPERATING_METRIC = re.compile(r"经营利润|营业利润|\boperating (?:profit|income)\b", re.IGNORECASE)
OTHER_METRIC = re.compile(
    r"利润|盈利|损益|毛利|净利|费用|成本|现金流|\b(?:profit|margin|expense|cash\s+flow)\b",
    re.IGNORECASE,
)
OTHER_MARGIN_BASIS = re.compile(r"毛利|净利润|gross profit|net (?:income|profit)|EBITDA", re.IGNORECASE)
YOY_MARGIN = re.compile(
    r"(?:(?:那|那么)[，,\s]*)?(?:与|和|跟)?(?:上(?:一)?年|前一年)(?:相?比)[，,\s]*"
    r"(?:经营)?利润率(?:涨了|上升了?|下降了?|变了|变化了?)多少[？?。]?"
    r"|(?:and\s+)?(?:by\s+)?how much did (?:the\s+)?(?:operating\s+)?margin "
    r"(?:rise|increase|fall|decline|change) (?:year over year|(?:compared with|versus) (?:the )?prior year)[?.]?",
    re.IGNORECASE,
)
BILINGUAL_SEGMENT = re.compile(r"([\u3400-\u9fff]{2,24})\s*[（(]([^()（）]{2,100})[）)](?:分部|业务)?")


def explicitly_included(text, name, *, boundary=r"\w"):
    matches = list(re.finditer(rf"(?<![{boundary}]){re.escape(name)}(?![{boundary}])", text, re.IGNORECASE))
    return bool(matches) and not any(EXCLUDE.search(text[:match.start()]) for match in matches)


def uniquely_named_business(previous, focus, catalog, as_of):
    ticker = focus.tickers[0]
    user_names = catalog.business_mentions(previous.question, as_of, include_excluded=True)
    focus_names = catalog.business_mentions(focus.business_scope, as_of, include_excluded=True)
    if len(focus_names) != 1:
        return None
    (name, scope_owner), = focus_names.items()
    if scope_owner != ticker:
        return None
    if ({word.casefold(): owner for word, owner in user_names.items()} == {name.casefold(): ticker}
        and explicitly_included(previous.question, name, boundary="A-Za-z0-9_")):
        return name
    if user_names or not (bilingual := BILINGUAL_SEGMENT.fullmatch(focus.business_scope.strip())):
        return None
    original, filed = bilingual.groups()
    company = catalog.companies[ticker]
    legal = {alias.casefold() for alias in (ticker, company["name"], *company["aliases"])}
    if (original.casefold() not in legal and filed.strip().casefold() == name.casefold()
        and explicitly_included(previous.question, original)):
        return name


def prior_operating_margin(request, context, catalog):
    """A comparable margin over the exact segment and operands just discussed."""
    focus = context.latest_focus
    previous = context.recent_users[-1] if context.recent_users else None
    if (
        not YOY_MARGIN.fullmatch(request.question.strip())
        or not focus or not focus.metric or not focus.business_scope or not previous
        or previous.turn_id != context.latest_focus_turn_id
        or context.pending_clarification or context.comparison_status != "inactive"
        or len(focus.tickers) != 1 or len(focus.fact_years) != 1
        or not all(
            REVENUE_METRIC.search(text) and OPERATING_METRIC.search(text) and not OTHER_MARGIN_BASIS.search(text)
            for text in (previous.question, focus.metric)
        )
    ):
        return None
    if not (name := uniquely_named_business(previous, focus, catalog, request.as_of)):
        return None
    year = focus.fact_years[0]
    if year <= 1900:
        return None
    return name, ResolvedIntent(
        question=request.question,
        tickers=focus.tickers,
        fact_years=[year, year - 1],
        metric="分部经营利润率",
        business_scope=focus.business_scope,
        formula="经营利润率 = 经营利润 ÷ 分部收入；同比变化 = 本期利润率 − 上年利润率",
        unit="百分点",
        history_source_turn_ids=[previous.turn_id],
    )


def propose_segment_margin(request, context, catalog):
    actual = request.question.strip()
    focus = context.latest_focus
    if (
        not MARGIN_FOLLOWUP.fullmatch(actual)
        or not focus
        or not focus.metric
        or not REVENUE_METRIC.search(focus.metric)
        or OTHER_METRIC.search(focus.metric)
        or not focus.business_scope
        or not context.recent_users
        or context.recent_users[-1].turn_id != context.latest_focus_turn_id
        or context.pending_clarification
        or context.comparison_status != "inactive"
        or len(focus.tickers) != 1
        or len(focus.fact_years) != 2
    ):
        return None
    current, prior = sorted(focus.fact_years, reverse=True)
    if current - prior != 1:
        return None
    previous = context.recent_users[-1]
    ticker = focus.tickers[0]
    in_prior_user = catalog.business_mentions(previous.question, request.as_of)
    in_prior_scope = catalog.business_mentions(focus.business_scope, request.as_of)
    names = {
        mention
        for mention, issuer in in_prior_scope.items()
        if issuer == ticker
        and any(
            name.casefold() == mention.casefold() and owner == ticker
            for name, owner in in_prior_user.items()
        )
    }
    if len(names) != 1:
        return None
    name = names.pop()
    prior_mention = next(value for value in in_prior_user if value.casefold() == name.casefold())
    eligible = {
        f.id
        for f in catalog.filings
        if f.ticker == ticker and f.fiscal_year == current and f.filed_at <= str(request.as_of)
    }
    if not eligible or (
        context.prior_report_ids and not eligible.intersection(context.prior_report_ids)
    ):
        return None
    periods = f"FY{current} and FY{prior}"
    description = f"{name} 同一分部披露口径下的利润率变化（{periods}）"
    query = (
        f"Compare {name} profit margins in {periods}. Report an explicitly labeled comparable "
        "segment measure only, using operating income divided by the same segment's net sales "
        "if those are the uniquely available compatible inputs. Indicate when another margin "
        "basis would differ. Do not infer a margin from parent-company totals."
    )
    intent = ResolvedIntent(
        question=query,
        tickers=[ticker],
        fact_years=[current, prior],
        metric="分部利润率",
        business_scope=focus.business_scope,
        history_source_turn_ids=[previous.turn_id],
    )
    research = Plan(
        action="retrieve",
        as_of=request.as_of,
        companies=[
            CompanyScope(ticker=ticker, source_mention=prior_mention, report_years=[current])
        ],
        period_basis="fact_fy",
        needs=[Need(id="n1", description=description, source_quote=actual)],
        tasks=[
            Task(
                id="t1",
                need_ids=["n1"],
                tickers=[ticker],
                dense_queries=[
                    f"{name} segment net sales operating income profit {periods} financial results",
                    f"{name} comparable segment profit margin gross margin operating margin disclosure {periods}",
                ],
                keywords=[
                    name,
                    "net sales",
                    "operating income",
                    "segment reporting",
                    "profit margin",
                ],
            )
        ],
        period_interpretation="Same segment and comparable reported periods from the earlier revenue comparison.",
        temporal_scope=TemporalScope(
            source="reading_context",
            source_quote=previous.question[:700],
            analysis_period=periods,
            rationale="Inherit the two fact years of the delivered revenue comparison.",
        ),
    )
    return intent, research, name
