"""Verified annual Data deliverables at the Supervisor boundary."""

import re
from typing import Literal

from finrag.agent.planner import Contract
from finrag.agent.scope import (
    SourceConstraint,
    explicit_fiscal_years,
    literal_versions,
    normalized_forms,
)
from finrag.financial.tools import (
    ALIASES,
    AnnualMetric,
    Formula,
    Reduction,
    RowDisplay,
    Target,
    compile_calculation,
    is_rate,
    render_receipt,
)

EXCLUDED_RATE = re.compile(
    r"(?<!不)(?<!不是)(?<!不要)(?:不问|不要|不用|不看|无需|别)(?:再)?(?:计算|算|看|问)?"
    r"(?:增长率|增速|百分比|涨幅|同比率)(?:了)?(?=[，。；、,.!?！？\s]|$)"
    r"|(?<!not )(?<!don't )\b(?:not (?:the )?|no |ignore (?:the )?)(?:growth rate|percentage|percent change)\b",
    re.IGNORECASE,
)
CASH_PPE_PROXY = re.compile(
    r"(?:经营(?:活动(?:产生的)?)?现金流(?:量|净额)?|\b(?:operating cash flow|OCF)\b)"
    r"\s*(?:减去?|−|-|minus|less)\s*"
    r"(?:现金(?:购[建置买]|买入?)(?:的)?固定资产(?:支出|金额)?"
    r"|gross cash cap(?:ital expenditures|ex)"
    r"|cash (?:purchases? of|paid for) (?:PP\s*&\s*E|property,? plant,? and equipment|property and equipment))",
    re.IGNORECASE,
)
REPORTED_FCF = re.compile(
    r"(?:公司|年报|管理层)(?:自己|自行)?(?:披露|定义|报告)的?(?:调整后)?自由现金流"
    r"|调整后自由现金流|净资本支出|(?:扣除|减去)(?:资产)?出售及?激励"
    r"|\b(?:reported|adjusted|issuer-defined|company-defined) (?:free cash flow|FCF)\b|\bnet of\b",
    re.IGNORECASE,
)
RATE_REQUEST = re.compile(
    r"百分比|百分之几|增长率|增速|涨幅|同比率|同比增幅|%|\b(?:percent(?:age)?|growth rate|YoY rate)\b", re.IGNORECASE,
)
CURRENCY_REQUEST = re.compile(
    r"美元|金额|差额|增长额|增加额|减少额|\b(?:USD|dollars?|absolute (?:change|increase|decrease))\b", re.IGNORECASE,
)


SAME_FILING = re.compile(
    r"(?:刚才(?:的)?那|同一)张表|\bthe same (?:table|statement)\b|"
    r"(?:这份|该份|同一份|上一份|刚才(?:的)?那份|上面(?:的)?那份)(?:\s*(?:SEC|10-K))?\s*(?:年报|财报|报告|10-K\b)"
    r"|(?<![A-Za-z0-9])(?:the same|that|this|the previous)\s+(?:annual report|10-K(?:/A)?|filing)(?![A-Za-z0-9/])",
    re.IGNORECASE,
)
POINTS = re.compile(r"百分点|\bpercentage[ -]points?\b", re.IGNORECASE)
AMOUNT_CHANGE = re.compile(r"差额|相差|(?:多|少|增|减)(?:了)?多少|增长额|减少额|\b(?:difference|how much (?:higher|lower))\b",
                           re.IGNORECASE)
ISSUER_RANK = re.compile(r"哪(?:一)?(?:家|个|家公司).{0,12}(?:高|低|多|少)|谁.{0,8}(?:高|低|多|少)"
                         r"|\bwhich\b.{0,45}\b(?:higher|lower|more|less)\b", re.IGNORECASE)
RESULT_UNITS = {"percent": "%", "usd_billions": "USD", "percentage_points": "percentage_points"}
SHOW_VALUES = re.compile(
    r"(?:列出?|给出|展示|显示|附上|分别|各自).{0,16}(?:金额|原值|原数|支出|余额|数值|两年|两期)"
    r"|(?:两年|两期|各年|原值|原数|金额|余额).{0,16}(?:列出?|给出|展示|显示|是多少|各多少)"
    r"|\b(?:list|show|give|report|include)\b.{0,36}\b(?:amounts?|balances?|values?|figures?|both years)\b",
    re.IGNORECASE,
)
ONLY_RESULT = re.compile(
    r"(?:只|仅)(?:要|给|报|列|看|显示)(?:我|出)?[^，。；,;]{0,12}差额|\bonly (?:the )?(?:difference|delta)\b",
    re.IGNORECASE,
)
HIDE_VALUES = re.compile(
    r"(?:不要|不必|不用|无需|不|别).{0,10}(?:列|展示|显示|金额|原值|数值|余额)"
    r"|(?:只|仅)(?:要|给|看|报)(?:我|出)?(?:增速|百分比|增长率|同比)"
    r"|\b(?:(?:omit|without|do not|don't).{0,24}(?:amounts?|balances?|figures?|values?)"
    r"|only (?:the )?(?:rate|growth|percentage))\b", re.IGNORECASE,
)


def requests_amounts(text):
    return bool(SHOW_VALUES.search(text) and not HIDE_VALUES.search(text))


class FilingPin(Contract):
    document_id: str
    accession: str


class FinancialDelivery(Contract):
    need_id: str
    metric: AnnualMetric
    targets: tuple[Target, ...]
    operation: Reduction | Literal["lookup", "issuer_comparison"]
    unit: Literal["source", "usd_billions", "percent", "percentage_points"]
    filings: tuple[FilingPin, ...] = ()
    outputs: tuple[Literal["values", "result", "order"], ...] = ("result",)
    result_only: bool = False
    ordered_operands: bool = False

    @property
    def reduction(self):
        if self.operation == "lookup":
            return None
        return "difference" if self.operation == "issuer_comparison" else self.operation


def matches_filing(document_id, evidence, catalog, as_of):
    """Check the exact published source of every excerpt before writing or joining."""
    filing = catalog.by_id.get(document_id)
    if not filing or not evidence:
        return False
    expected = {
        "document_id": filing.id, "ticker": filing.ticker, "fiscal_year": filing.fiscal_year,
        "filed_at": str(filing.filed_at), "source_url": str(filing.source_url),
    }
    return filing.filed_at <= str(as_of) and all(
        all(row.get(k) == v for k, v in expected.items()) for row in evidence
    )


def verified_history_sources(result, catalog, cutoff):
    """Apply the same citation and ranking checks to memory projection and execution."""
    if result.disclosure_as_of != cutoff:
        return False
    snapshot = result.presentation
    if snapshot:
        if snapshot.as_of != cutoff:
            return False
        for pin in snapshot.citations.values():
            doc = catalog.by_id.get(pin.document_id)
            if (not doc or doc.id not in result.report_document_ids or doc.sha256 != pin.document_hash
                    or doc.filed_at > cutoff.isoformat()):
                return False
    order = result.peer_order
    if not order:
        return True
    focus = result.resolved_intent
    pair = (order.higher, order.lower)
    if (not focus or order.metric != focus.metric or order.higher.ticker == order.lower.ticker
            or (order.explained_issuer and order.explained_issuer not in focus.tickers)
            or {x.ticker for x in pair} != set(focus.tickers)
            or {x.year for x in pair} != set(focus.fact_years)):
        return False
    for pin in pair:
        doc = catalog.by_id.get(pin.document_id)
        if (not doc or doc.id not in result.report_document_ids or doc.sha256 != pin.document_hash
                or doc.ticker != pin.ticker or doc.filed_at > cutoff.isoformat()):
            return False
    return True


def filing_scope(request, context, catalog, plan, targets, prior_turns, *, audit=None, prior_filing_quote=""):
    """A named report or an explicit same-filing reference outranks the fact years."""
    confirmed = request.confirmed_context or {}
    candidates = [f for f in catalog.filings if f.ticker in targets and f.filed_at <= str(request.as_of)]
    reference = SAME_FILING.search(request.question)
    companies = plan.companies
    origin = getattr(context, "latest_focus_turn_id", None) if getattr(context, "latest_focus", None) else None
    if prior_filing_quote and (not prior_filing_quote.strip() or prior_filing_quote not in request.question):
        # A copied historical reference is not a new directive. It is redundant
        # only if the linked edition is already the *only* eligible selection.
        previous = next((t for t in prior_turns if t.id == origin), None)
        prior = previous.result if previous and previous.can_update_context else None
        if (not prior or not prior_filing_quote.strip() or prior_filing_quote not in previous.input.raw_message
                or not SAME_FILING.search(prior_filing_quote) or len(companies) != 1
                or targets != {companies[0].ticker} or len(prior.report_document_ids) != 1
                or set(prior.report_document_ids) != set(catalog.documents(companies[0], request.as_of))
                or not verified_history_sources(prior, catalog, request.as_of)):
            return (), True
        if audit is not None:
            audit["redundant_historical_reference"] = True
    if reference and origin and not prior_filing_quote and not prior_turns:
        # A new, explicitly named report can be the antecedent in this very turn.
        prefix = request.question[:reference.start()]
        named, _, _ = literal_versions(normalized_forms(prefix), catalog.companies, ())
        if len(named) == 1 and catalog.mentions(catalog.issuer_text(prefix, request.as_of)) == targets:
            reference = None
    if prior_filing_quote or (reference and origin):
        # Resolve the historical document before applying model preferences. A
        # proposed amendment or a different year must not replace that document.
        previous = next((turn for turn in prior_turns if turn.id == origin), None)
        prior = previous.result if previous and previous.can_update_context else None
        if not prior or prior.resolved_intent != context.latest_focus:
            return (), True
        matching = {f.id for f in candidates if f.id in prior.report_document_ids}
        # A ranked pair can have a single cited explanation. Only that actual
        # citation can disambiguate an implicit follow-up across SEC editions.
        order = prior.peer_order
        mentioned = catalog.mentions(catalog.issuer_text(request.question, request.as_of))
        if (order and order.explained_issuer and targets == {order.explained_issuer}
                and not mentioned and prior.presentation and prior.disclosure_as_of == request.as_of
                and order.explained_issuer in {order.higher.ticker, order.lower.ticker}
                and all(pin.document_id in matching
                        and catalog.by_id[pin.document_id].sha256 == pin.document_hash
                        for pin in prior.presentation.citations.values())):
            matching = {pin.document_id for pin in prior.presentation.citations.values()}
        elif len(prior.report_document_ids) != 1 and (
            len(targets) != 1 or prior.disclosure_as_of != request.as_of
            or catalog.mentions(catalog.issuer_text(request.question, request.as_of)) != targets
            or any(key not in catalog.by_id or catalog.by_id[key].filed_at > str(request.as_of)
                   for key in prior.report_document_ids)
            or matching != {doc for c in plan.companies if c.ticker in targets
                            for doc in catalog.documents(c, request.as_of)}
        ):
            return (), True
        if len(matching) != 1:
            return (), True
        # Only the selected document fixes the report year. The requested
        # column may refer to an earlier period, even in a mixed-period plan.
        source = catalog.by_id[next(iter(matching))]
        companies = [
            c.model_copy(update={"report_years": [source.fiscal_year]}) if c.ticker == source.ticker else c
            for c in companies
        ]
        request = request.within_documents(matching)
        if audit is not None:
            audit["filing_origin_turn_id"] = previous.id
    constraint = SourceConstraint.resolve(request, catalog, companies, targets=targets)
    if constraint is not None:
        if audit is not None:
            audit["source_constraint"] = constraint.trace(catalog)
        return (() if constraint.ambiguous_version else constraint.document_ids), True

    if reference:
        # A second clause can point back to a single filing named earlier in this turn.
        # Never infer this from "previous" or from an ambiguous annual/amended pair.
        prefix = request.question[:reference.start()]
        if (re.match(r"同一份|the same\b", reference.group(), re.IGNORECASE)
                and not prior_turns and getattr(context, "latest_focus", None) is None
                and plan.period_basis == "report_fy" and len(targets) == 1
                and catalog.mentions(catalog.issuer_text(prefix, request.as_of)) == targets):
            years = explicit_fiscal_years(prefix)
            scopes = [company for company in plan.companies if company.ticker in targets]
            if len(scopes) == len(years) == 1 and set(scopes[0].report_years) == years:
                documents = catalog.documents(scopes[0], request.as_of)
                if len(documents) == 1:
                    return tuple(documents), True
        return (), True

    scoped = bool(confirmed.get("companies") or confirmed.get("report_years")
                  or plan.period_basis in {"report_fy", "mixed"})
    return (tuple(sorted({key for company in plan.companies for key in catalog.documents(company, request.as_of)}))
            if scoped else ()), False


def requested_metrics(text):
    """Ignore standalone exclusions only. Never convert an excluded label into authorization."""
    positive = []
    for part in re.split(r"[。；;!?！？,，]", text):
        part = part.strip()
        excluded = re.fullmatch(
            r"(?:不要|别|不|无需|do not|don't|not|exclude|ignore)\s*"
            r"(?:再|算成|计算|用|算|看|use|compute|calculate)?\s*(.+)", part, re.IGNORECASE,
        )
        if excluded and any(re.fullmatch(alias, excluded[1], re.IGNORECASE) for alias in ALIASES.values()):
            continue
        positive.append(part)
    return quoted_metrics(" ".join(positive))


def quoted_metrics(text):
    mentions = [(metric, match.start(), match.end()) for metric, pattern in ALIASES.items()
                for match in re.finditer(pattern, text, re.IGNORECASE)]
    # A nested alias does not identify a separate metric, e.g. 毛利 in 毛利率.
    return {metric for metric, start, end in mentions if not any(
        a <= start and end <= b and b - a > end - start for _, a, b in mentions
    )}


FCF_ALIASES = {"free_cash_flow", "free_cash_flow_proxy"}


def binds_metric(intent_metric, tool_metric, question):
    proposed = re.sub(r"[\s-]+", "_", (intent_metric or "").strip().casefold())
    # When the numeric quote itself establishes the scope, accept statement
    # labels with an explicit consolidation prefix as well as canonical IDs.
    if re.search(r"合并|全公司|\bconsolidated\b", question, re.IGNORECASE):
        proposed = proposed.removeprefix("consolidated_")
    if tool_metric == "revenue" and proposed == "net_sales":
        # Require explicit total sales language. Product and segment sales are distinct.
        return bool(re.search(
            r"(?:合并|全公司|总计)(?:口径)?的?净销售额|\b(?:consolidated|total) net sales\b",
            question, re.IGNORECASE,
        )) and not re.search(r"分部|地区|产品|业务线|\b(?:segment|region|product|division)s?\b", question, re.IGNORECASE)
    if tool_metric != "fcf":
        return proposed == tool_metric
    formula = CASH_PPE_PROXY.search(question)
    if formula:
        # Protect against a qualifier attached directly to the purchase operand.
        suffix = re.split(r"[。！？!?；;]", question[formula.end():], maxsplit=1)[0]
        if REPORTED_FCF.search(suffix) or re.match(r"\s*[（(]?\s*(?:净额|净支出)", suffix):
            return False
        return proposed == "fcf" or proposed in FCF_ALIASES
    return proposed == "fcf" and not REPORTED_FCF.search(question)


# Only a whole, explicitly withdrawn operation can be dropped from a
# dimension check. Retain amounts, units, requested values and joint outputs.
def current_dimension(question):
    first, *rest = re.split(r"[，,;；。]", question, maxsplit=1)
    if not rest:
        return question
    cancelled = re.fullmatch(
        r"(?:(?:刚才|上次|之前|原来)的?)?(.+?)(?:先)?(?:放下|不看了?|不用了|不算了)"
        r"|(?:skip|ignore|drop|set aside) (?:the )?(?:previous )?(.+)",
        first.strip(), re.IGNORECASE,
    )
    if cancelled:
        operation = cancelled[1] or cancelled[2]
        if ((AMOUNT_CHANGE.fullmatch(operation) and RATE_REQUEST.search(rest[0]))
                or (RATE_REQUEST.fullmatch(operation) and AMOUNT_CHANGE.search(rest[0]))):
            return rest[0]
    return question


def compatible_output(call, question, intent, display, *, include_values=False):
    """A quoted historical objective may supply scope, never override the current dimension."""
    if is_rate(call.annual_metric) or call.operation not in {"lookup", "difference", "yoy"}:
        return True
    unit = (getattr(intent, "unit", None) or "").lower()
    # A correction can mention the discarded unit as well as the desired output.
    target = re.split(r"换成|改成|改为|改用|\b(?:switch|convert|change)\s+(?:it\s+)?to\b", question, flags=re.IGNORECASE)[-1]
    target = EXCLUDED_RATE.sub("", current_dimension(target))
    currency = bool(CURRENCY_REQUEST.search(target)) or display == "usd_billions"
    rate = bool(RATE_REQUEST.search(target))
    if currency and rate:
        # A percentage change and its two amounts share operands. An absolute
        # change is a separate computation and cannot be satisfied this way.
        return (call.operation == "yoy" and len(call.targets) == 2 and (include_values or requests_amounts(target))
                and not AMOUNT_CHANGE.search(target))
    if rate:
        return call.operation == "yoy"
    if currency:
        if AMOUNT_CHANGE.search(target) or getattr(intent, "formula", None) == "difference":
            return call.operation == "difference"
        return call.operation != "yoy"
    if getattr(intent, "formula", None) in {"lookup", "difference", "yoy"}:
        return call.operation == intent.formula
    if unit in {"percent", "%", "percentage"}:
        return call.operation == "yoy"
    if unit in {"usd", "usd_billions", "usd_millions"}:
        return call.operation != "yoy"
    return True


AVERAGE = re.compile(r"平均(?:值|数)?|\b(?:average|arithmetic mean)\b", re.IGNORECASE)
NON_ARITHMETIC = re.compile(r"加权|复合增长|年均增|几何平均|\b(?:weighted|geometric|CAGR)\b", re.IGNORECASE)


def project_delivery(call, needs, display, report_ids, catalog, request, intent, *, objective, owners, rank_pair, execution=None):
    """Validate a proposed calculation against the current request, never a model's invented inputs."""
    metric = call.annual_metric
    if not compatible_output(call, objective, intent, display, include_values=bool(execution and execution.values_for)):
        return ()
    if execution:
        # The planner owns the operation and requested outputs. Reject incompatible
        # dimensions and explicit contradictions instead of demanding a trigger word.
        if (NON_ARITHMETIC.search(objective)
                or (AVERAGE.search(objective) and call.operation != "average")
                or (call.operation == "average" and not (AVERAGE.search(objective)
                    or execution.operation_quote or getattr(intent, "formula", None) == "average"))
                or (call.operation == "average" and (AMOUNT_CHANGE.search(objective) or RATE_REQUEST.search(objective)))
                or (POINTS.search(objective) and call.operation != "percentage_point_change")
                or (call.operation == "percentage_point_change" and ("%" in objective or AMOUNT_CHANGE.search(objective))
                    and not POINTS.search(objective))
                or (is_rate(metric) and display != "source")
                or (metric == "fcf" and (REPORTED_FCF.search(objective)
                                        or not {"operating_cash_flow", "cash_ppe"} <= quoted_metrics(objective)))
                or (call.operation == "lookup" and (AMOUNT_CHANGE.search(objective)
                                                     or RATE_REQUEST.search(objective)))):
            return ()
        return financial_deliveries(call, needs, display, report_ids, catalog, request.as_of,
                                    rank_pair=rank_pair, owners=owners, objective=objective,
                                    value_ids=set(execution.values_for))
    if bool(AVERAGE.search(objective)) != (call.operation == "average") or NON_ARITHMETIC.search(objective):
        return ()
    if call.operation == "average" and (AMOUNT_CHANGE.search(objective) or RATE_REQUEST.search(objective)
                                        or POINTS.search(objective)):
        return ()
    if is_rate(metric) and (display != "source"
                            or (call.operation == "percentage_point_change" and not POINTS.search(objective))
                            or re.search(r"增长率|增速|涨幅|\bgrowth rate\b", objective, re.IGNORECASE)):
        return ()
    if call.operation == "average" and not all(n.source_quote in request.question for n in needs):
        return ()
    if metric in Formula and call.reduction == "difference" and not (
        AMOUNT_CHANGE.search(objective) or ISSUER_RANK.search(objective)
    ):
        return ()
    if metric in Formula and call.reduction == "yoy" and not RATE_REQUEST.search(objective):
        return ()
    if metric in Formula and (call.reduction or AMOUNT_CHANGE.search(objective) or AVERAGE.search(objective)):
        if any(n.source_quote not in request.question for n in needs):
            return ()
        if metric == "fcf" and (not CASH_PPE_PROXY.search(request.question) or REPORTED_FCF.search(request.question)):
            return ()
        if metric not in quoted_metrics(objective):
            return ()
    if not call.reduction and metric in Formula and RATE_REQUEST.search(objective) and not is_rate(metric):
        return ()
    return financial_deliveries(call, needs, display, report_ids, catalog, request.as_of,
                                rank_pair=rank_pair, owners=owners, objective=objective)


def requested_reduction(deliveries):
    operations = {d.reduction for d in deliveries if d.reduction}
    if len(operations) > 1:
        raise ValueError("multiple_reductions")
    return next(iter(operations), None)


def financial_deliveries(call, needs, display, report_ids, catalog, as_of, *, rank_pair=False, owners=None,
                         objective=None, value_ids=None):
    """Project one authorized metric into per-need result and presentation contracts."""
    metric = call.annual_metric
    pins = tuple(FilingPin(document_id=key, accession=catalog.by_id[key].accession) for key in report_ids)
    deliveries = []
    objective = objective if objective is not None else " ".join(n.source_quote for n in needs)
    amount_ids = {n.id for n in needs if requests_amounts(n.source_quote)}
    for need in needs:
        quote = need.source_quote
        named = requested_metrics(quote)
        if (not named and quoted_metrics(quote)) or named - {metric, *call.metrics}:
            return ()
        targets = tuple(call.targets)
        operation = call.reduction or "lookup"
        show_values = requests_amounts(objective) and (not amount_ids or need.id in amount_ids)
        if call.operation == "yoy" and len(targets) > 2:
            targets = tuple(t for t in targets if t.ticker in (owners or {}).get(need.id, ()))
            if not targets or POINTS.search(quote) or ISSUER_RANK.search(quote):
                return ()
        elif POINTS.search(quote):
            if not is_rate(metric) or len(targets) != 2 or operation not in {"lookup", "percentage_point_change"}:
                return ()
            operation = "percentage_point_change"
            show_values = bool(
                named == {metric}
                and re.search(r"各|分别|两年|两家|每年|是多少|呢[？?]|\b(?:both|each|margins)\b", quote, re.IGNORECASE)
                and not re.search(r"只(?:给|看|问|算|要)|仅(?:给|看|问|算|要)|\bonly\b", quote, re.IGNORECASE)
            )
        elif (rank_pair or ISSUER_RANK.search(quote)) and len({t.ticker for t in targets}) > 1:
            if operation != "difference":
                return ()
            operation = "issuer_comparison"
        elif operation == "lookup":
            years = explicit_fiscal_years(quote)
            issuers = catalog.mentions(catalog.issuer_text(quote, as_of))
            assigned = (owners or {}).get(need.id)
            # A verified multi-owner need can include a prior issuer absent
            # from this turn's text. A single-owner quote still narrows the task.
            if assigned and len(assigned) > 1 and issuers < assigned:
                issuers = assigned
            targets = tuple(t for t in targets if (not years or t.year in years)
                            and (not issuers or t.ticker in issuers) and (not assigned or t.ticker in assigned))
            if not targets:
                return ()
            if AMOUNT_CHANGE.search(quote):
                # Older annual formula proposals omit the outer subtraction.
                if (metric not in Formula or is_rate(metric) or metric not in named or len(targets) != 2
                        or targets[0].ticker != targets[1].ticker or abs(targets[0].year - targets[1].year) != 1
                        or RATE_REQUEST.search(objective)):
                    return ()
                operation = "difference"
        unit = "percent" if is_rate(metric) or operation == "yoy" else display
        if operation == "percentage_point_change":
            unit = "percentage_points"
        if value_ids is not None:
            show_values = need.id in value_ids
            if (show_values and HIDE_VALUES.search(quote)) or (not show_values and requests_amounts(quote)):
                return ()
        outputs = ("values",) if operation == "lookup" else ("values", "result") if show_values else ("result",)
        deliveries.append(FinancialDelivery(need_id=need.id, metric=metric, targets=targets,
                                            operation=operation, unit=unit, filings=pins, outputs=outputs,
                                            result_only=not show_values and bool(ONLY_RESULT.search(objective))))
    try:
        compile_calculation(call, requested_reduction(deliveries))
    except ValueError:
        return ()
    return tuple(deliveries)


def delivery_rows(delivery, receipt, selected_operation):
    """Require the assigned metric, exact ordered input set, unit and filing identity."""
    selected = {delivery.operation, delivery.reduction}
    if delivery.metric in Formula:
        selected.update({delivery.metric, "lookup"})
    if receipt.error_code or not selected_operation or selected_operation not in selected:
        return []
    expected = {(t.ticker, t.year) for t in delivery.targets}
    pins = {(f.document_id, f.accession) for f in delivery.filings}
    metrics = Formula.get(delivery.metric, (delivery.metric,))
    rows = []
    for row in receipt.values:
        if row.metric != delivery.metric or (pins and any((f.document_id, f.accession) not in pins for f in row.operands)):
            continue
        annual = row.reduction is None
        if annual and delivery.reduction and "values" not in delivery.outputs:
            continue
        if not annual and row.reduction != delivery.reduction:
            continue
        keys = [(f.ticker, f.fact_fy) for f in row.operands]
        if not keys or not set(keys) <= expected:
            continue
        if not annual:
            order = tuple(i.target for i in row.inputs)
            if row.reduction == "yoy":
                if order not in tuple(zip(delivery.targets[::2], delivery.targets[1::2], strict=True)):
                    continue
            elif (not delivery.ordered_operands
                  and (row.reduction == "percentage_point_change" or selected_operation in {*Formula, "lookup"})
                  and len({t.ticker for t in delivery.targets}) == 1):
                if order != tuple(sorted(delivery.targets, key=lambda t: t.year, reverse=True)):
                    continue
            elif order != delivery.targets:
                continue
            if keys != [(t.ticker, t.year) for t in order for _ in metrics]:
                continue
        if tuple(f.metric for f in row.operands) != metrics * (1 if annual else len(row.inputs)):
            continue
        unit = "percent" if annual and is_rate(delivery.metric) else delivery.unit
        if row.unit != RESULT_UNITS.get(unit, row.operands[0].currency):
            continue
        rows.append(row)
    return rows


def delivery_status(delivery, rows):
    expected = {(t.ticker, t.year) for t in delivery.targets}
    seen = {(f.ticker, f.fact_fy) for row in rows for f in row.operands}
    if not seen:
        return "missing"
    if delivery.reduction and not any(row.reduction == delivery.reduction for row in rows):
        return "partial"
    if "values" in delivery.outputs and any(row.reduction is None for row in rows):
        annual = {(f.ticker, f.fact_fy) for row in rows if row.reduction is None for f in row.operands}
        if annual != expected:
            return "partial"
    return "complete" if seen == expected else "partial"


def scoped_receipt(deliveries, receipt, selected_operation):
    if not deliveries:
        return receipt, {}
    matches = {need.need_id: delivery_rows(need, receipt, selected_operation) for need in deliveries}
    statuses = {need.need_id: delivery_status(need, matches[need.need_id]) for need in deliveries}
    values = [row for row in receipt.values if any(row in rows for rows in matches.values())]
    if values != receipt.values:
        receipt = receipt.model_copy(update={"values": values, "previous": None})
    return receipt, statuses


def receipt_display(deliveries, receipt, selected_operation=None, *, compared_issuers=False):
    """Derive visibility from the needs which actually own each verified row."""
    owners = [[] for _ in receipt.values]
    for need in deliveries:
        rows = delivery_rows(need, receipt, selected_operation or need.reduction or "lookup")
        has_annual = any(row.reduction is None for row in rows)
        for i, row in enumerate(receipt.values):
            if row in rows:
                owners[i].append((need, not has_annual and "values" in need.outputs))
    return tuple(
        RowDisplay(
            show_inputs=any(show for _, show in group),
            result_only=bool(group) and all(n.result_only and not show for n, show in group),
            order_only=bool(group) and all(
                n.operation == "issuer_comparison" and "order" in n.outputs and "result" not in n.outputs
                for n, _ in group
            ),
            compared_issuers=compared_issuers or any(n.operation == "issuer_comparison" for n, _ in group),
        )
        for group in owners
    )


def check_displayed_results(deliveries, receipt, statuses, text, usd_billions, *,
                            selected_operation=None, show_report=False):
    """Retain only verified Data lines and downgrade affected needs after assembly."""
    if not deliveries:
        return text
    expected = render_receipt(
        receipt, usd_billions=usd_billions, show_report=show_report,
        display=receipt_display(deliveries, receipt, selected_operation),
    )
    if text == expected:
        return text
    # A computation owns exactly one line. Source and fiscal notices follow those lines.
    lines = set(text.splitlines())
    canonical = expected.split("\n\n")
    for need in deliveries:
        if statuses.get(need.need_id) != "complete":
            continue
        rows = delivery_rows(need, receipt, selected_operation or need.reduction or "lookup")
        if not rows or (need.reduction and not any(row.reduction for row in rows)):
            statuses[need.need_id] = "missing"
        elif any(canonical[receipt.values.index(row)] not in lines for row in rows):
            statuses[need.need_id] = "partial" if text.strip() else "missing"
    return "\n\n".join(line for line in canonical if line in lines)
