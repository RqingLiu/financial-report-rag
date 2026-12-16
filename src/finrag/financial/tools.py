"""Bounded financial lookup and versioned Decimal calculations."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, localcontext
from itertools import pairwise
from typing import Literal

from pydantic import Field, model_validator

from finrag.agent.planner import Contract
from finrag.financial.facts import Fact, Metric

AnnualMetric = Metric | Literal["gross_margin", "net_margin", "fcf"]
Reduction = Literal["difference", "yoy", "average", "percentage_point_change"]
# The last two operation names remain readable for previously saved proposals.
Operation = Literal["lookup", "difference", "yoy", "average", "percentage_point_change", "gross_margin", "fcf"]


@dataclass(frozen=True)
class Definition:
    label: str
    aliases: str
    inputs: tuple[Metric, ...] = ()
    method: Literal["filed", "ratio", "subtract"] = "filed"
    formula: str = ""

    @property
    def operations(self):
        if self.method == "ratio":
            return ("lookup", "average", "percentage_point_change")
        return ("lookup", "average", "difference", "yoy")


# The same definitions drive model capabilities, register validation, the
# calculation graph and rendering. Aliases recognize labels, not task syntax.
METRICS: dict[AnnualMetric, Definition] = {
    "revenue": Definition("合并营收", r"(?:营收|营业收入|总收入|净收入|收入|净销售额|(?:net )?revenue|net sales)"),
    "gross_profit": Definition("合并毛利", r"(?:毛利润?|gross profit)"),
    "net_income": Definition("合并净利润", r"(?:净利润|净利(?!率|息|差|润)|净收益|net (?:income|profit))"),
    "operating_cash_flow": Definition("经营现金流",
        r"(?:经营(?:活动(?:产生的)?)?净?现金流(?:量)?|operating cash flow|cash flows? from operating activities)"),
    "cash_ppe": Definition("现金购建固定资产支出", r"(?:现金购建固定资产支出|cash ppe purchases)"),
    "inventory": Definition("期末库存", r"(?:期末库存|期末存货|ending inventory)"),
    "net_margin": Definition("合并净利率", r"(?:净利率|净利润率|net (?:profit )?margin)",
                             ("net_income", "revenue"), "ratio", "net income / revenue × 100"),
    "gross_margin": Definition("合并毛利率", r"(?:毛利率|gross margin)",
                               ("gross_profit", "revenue"), "ratio", "gross profit / revenue × 100"),
    "fcf": Definition("自由现金流代理值", r"(?:自由现金流(?:代理值)?|free cash flow(?: proxy)?)",
                      ("operating_cash_flow", "cash_ppe"), "subtract", "operating cash flow − cash PPE purchases"),
}
DERIVED = {key: spec for key, spec in METRICS.items() if spec.inputs}
Formula = {name: spec.inputs for name, spec in DERIVED.items()}
ALIASES = {name: spec.aliases for name, spec in METRICS.items()}
LABELS = {name: spec.label for name, spec in METRICS.items()} | {"yoy": "同比", "difference": "差额"}


def registered_metrics():
    groups = defaultdict(list)
    for key, spec in METRICS.items():
        groups[spec.operations].append(f"{key}={spec.label}" + (f"({spec.formula})" if spec.inputs else ""))
    return "；".join(f"[{','.join(ops)}] " + "、".join(labels) for ops, labels in groups.items())


def is_rate(metric):
    return metric in DERIVED and DERIVED[metric].method == "ratio"


MISSING_REASONS = {
    "no_eligible_fact": "截止日前的可用财报缺少这一口径的金额",
    "conflicting_eligible_disclosures": "合格披露的金额或期间冲突",
    "incompatible_currency": "币种不一致",
    "incompatible_period_or_filing": "期间或财报版本不一致",
    "nonpositive_ratio_denominator": "分母为零或负值",
    "unexpected_ppe_outflow_sign": "购建固定资产现金支出的方向无法核对",
    "cross_issuer_difference_requires_same_fiscal_label": "两家公司对应的财年不同",
}


class Target(Contract):
    ticker: str = Field(pattern=r"^[A-Z0-9.-]{1,16}$")
    year: int = Field(ge=1900, le=9999)


class ToolCall(Contract):
    operation: Operation
    metric: AnnualMetric | None = None
    targets: list[Target] = Field(min_length=1, max_length=6)

    @model_validator(mode="after")
    def operands_match(self):
        keys = {(t.ticker, t.year) for t in self.targets}
        if len(keys) != len(self.targets):
            raise ValueError("duplicate_financial_targets")
        if (self.metric is None) != (self.operation in Formula):
            raise ValueError("financial_metric_required_or_not_applicable")
        if self.operation == "average":
            years = sorted(t.year for t in self.targets)
            if (len(years) < 2 or len({t.ticker for t in self.targets}) != 1
                    or years[-1] - years[0] + 1 != len(years)):
                raise ValueError("average_requires_consecutive_same_issuer")
        if self.metric and self.operation not in METRICS[self.metric].operations:
            raise ValueError("rate_requires_explicit_percentage_points" if is_rate(self.metric)
                             else "percentage_points_require_rate")
        if self.operation in {"difference", "percentage_point_change"} and len(self.targets) != 2:
            raise ValueError("financial_comparison_requires_two_targets")
        if self.operation == "yoy":
            if len(self.targets) % 2 or any(
                current.ticker != previous.ticker or current.year != previous.year + 1
                for current, previous in self.year_pairs()
            ):
                raise ValueError("yoy_requires_consecutive_same_issuer")
            if len({t.ticker for t in self.targets}) != len(self.targets) // 2:
                raise ValueError("duplicate_yoy_issuer")
        return self

    def year_pairs(self):
        return zip(self.targets[::2], self.targets[1::2], strict=True)

    @property
    def annual_metric(self):
        return self.metric or self.operation

    @property
    def metrics(self):
        return Formula.get(self.annual_metric, (self.annual_metric,))

    @property
    def reduction(self):
        return None if self.operation in {"lookup", *DERIVED} else self.operation


class AnnualInput(Contract):
    target: Target
    value: Decimal
    unit: str


class Computation(Contract):
    metric: AnnualMetric
    reduction: Reduction | None = None
    inputs: tuple[AnnualInput, ...] = ()
    direction: Literal["increase", "decrease", "unchanged"] | None = None
    name: str
    value: Decimal
    unit: str
    operands: list[Fact]
    formula: str


class Receipt(Contract):
    values: list[Computation]
    missing: list[str]
    error_code: str | None = None
    version: Literal["decimal-v1"] = "decimal-v1"
    previous: Fact | None = None


def select_fact(facts, cutoff):
    eligible = [f for f in facts if f.filed <= cutoff]
    if not eligible:
        return None, "no_eligible_fact"
    if len({(f.value, f.currency, f.start, f.end) for f in eligible}) != 1:
        return None, "conflicting_eligible_disclosures"
    return max(eligible, key=lambda f: (f.basis == "original_annual", f.filed, f.document_id, f.anchor)), None


def annual_value(metric, operands):
    """Evaluate one registered metric. Only raw facts from a single statement period can combine."""
    a = operands[0]
    spec = DERIVED.get(metric)
    if not spec:
        return Computation(metric=metric, name=LABELS[metric], value=a.value, unit=a.currency,
                           operands=operands, formula="filed_value")
    b = operands[1]
    if a.currency != b.currency:
        raise ValueError("incompatible_currency")
    if (a.ticker, a.fact_fy, a.start, a.end, a.document_id, a.accession, a.document_hash, a.filed) != (
        b.ticker, b.fact_fy, b.start, b.end, b.document_id, b.accession, b.document_hash, b.filed
    ):
        raise ValueError("incompatible_period_or_filing")
    with localcontext() as ctx:
        ctx.prec = 38
        if spec.method == "ratio":
            if b.value <= 0:
                raise ValueError("nonpositive_ratio_denominator")
            value, unit = a.value / b.value * 100, "%"
        else:
            if b.metric == "cash_ppe" and b.value < 0:
                raise ValueError("unexpected_ppe_outflow_sign")
            value, unit = a.value - b.value, a.currency
    return Computation(metric=metric, name=LABELS[metric], value=value, unit=unit,
                       operands=operands, formula=spec.formula)


def comparison_read(call: ToolCall):
    """Read both years together for a confirmed single-target lookup."""
    target, = call.targets
    return call.model_copy(update={
        "targets": [target, target.model_copy(update={"year": target.year - 1})],
    })


def comparative_fact(current, candidates, cutoff):
    def same_basis(prior):
        contiguous = (current.start - prior.end).days == 1 if current.start else (
            350 <= (current.end - prior.end).days <= 380
        )
        return (
            prior.basis == "comparative_annual"
            and (prior.ticker, prior.metric, prior.currency) == (current.ticker, current.metric, current.currency)
            and prior.fact_fy + 1 == current.fact_fy
            and prior.report_fy == current.report_fy
            and (prior.document_id, prior.document_hash, prior.accession, prior.filed, prior.source_url)
            == (current.document_id, current.document_hash, current.accession, current.filed, current.source_url)
            and contiguous
        )

    return select_fact([fact for fact in candidates if same_basis(fact)], cutoff)[0]


class CalculationPlan(Contract):
    """Bounded graph. Each group indexes annual nodes in call.targets, in operand order."""
    metric: AnnualMetric
    source_metrics: tuple[Metric, ...]
    reduction: Reduction | None
    groups: tuple[tuple[int, ...], ...]
    keep_annual: bool


def compile_calculation(call, reduction=None, *, ordered_operands=False):
    operation = reduction or call.reduction
    if operation and operation != call.reduction:
        # Old proposals express a derived metric as an operation. Validate the
        # corresponding canonical call before adding a second computation.
        if call.reduction or call.annual_metric not in DERIVED:
            raise ValueError("unassigned_reduction")
        ToolCall(operation=operation, metric=call.annual_metric, targets=call.targets)
    indices = tuple(range(len(call.targets)))
    groups = ()
    if operation == "yoy":
        groups = tuple(zip(indices[::2], indices[1::2], strict=True))
    elif operation:
        if (not ordered_operands
                and (operation == "percentage_point_change" or (operation == "difference" and not call.reduction))
                and call.targets[0].ticker == call.targets[1].ticker):
            indices = tuple(sorted(indices, key=lambda i: call.targets[i].year, reverse=True))
        groups = (indices,)
    return CalculationPlan(metric=call.annual_metric, source_metrics=call.metrics,
                           reduction=operation, groups=groups, keep_annual=not call.reduction)


def reduce_values(operation, rows, cutoff, pinned):
    """Reduce unrounded annual nodes and preserve both annual inputs and their source facts."""
    metric = rows[0].metric
    operands = [f for row in rows for f in row.operands]
    if len({f.currency for f in operands}) != 1 or len({r.unit for r in rows}) != 1:
        raise ValueError("incompatible_currency")
    inputs = tuple(AnnualInput(target=Target(ticker=r.operands[0].ticker, year=r.operands[0].fact_fy),
                               value=r.value, unit=r.unit) for r in rows)
    peer = len({x.target.ticker for x in inputs}) > 1
    if peer and operation == "difference" and len({x.target.year for x in inputs}) > 1:
        raise ValueError("cross_issuer_difference_requires_same_fiscal_label")
    if not peer:
        ordered = sorted(rows, key=lambda r: r.operands[0].fact_fy)
        for prev, current in pairwise(ordered):
            for a, b in zip(current.operands, prev.operands, strict=True):
                if a.fact_fy == b.fact_fy + 1:
                    adjacent = (a.start == b.end + timedelta(days=1) if a.start
                                else 350 <= (a.end - b.end).days <= 380)
                    if not adjacent or (pinned and a.report_fy == b.report_fy
                                        and comparative_fact(a, [b], cutoff) is None):
                        raise ValueError("incompatible_period_or_filing")
                elif a.end <= b.end:
                    raise ValueError("incompatible_period_or_filing")
    direction = None
    with localcontext() as ctx:
        ctx.prec = 38
        if operation == "average":
            value = sum(x.value for x in inputs) / len(inputs)
            name, unit, formula = LABELS[metric] + "算术平均值", inputs[0].unit, "sum / count"
        else:
            a, b = inputs
            value = a.value - b.value
            if not peer and a.target.year > b.target.year:
                direction = "increase" if value > 0 else "decrease" if value < 0 else "unchanged"
            if operation == "percentage_point_change":
                name = LABELS[metric] + ("差额" if peer else "变动")
                unit, formula = "percentage_points", "A rate − B rate" if peer or a.target.year < b.target.year else "newer rate − older rate"
            elif operation == "yoy":
                if b.value <= 0:
                    raise ValueError("nonpositive_ratio_denominator")
                value = value / b.value * 100
                name, unit, formula = LABELS[operation], "%", "(current − previous) / previous × 100"
            elif operation == "difference":
                name, unit, formula = LABELS[operation], a.unit, "A − B"
            else:
                raise ValueError("unsupported_reduction")
    return Computation(metric=metric, reduction=operation, inputs=inputs, direction=direction,
                       name=name, value=value, unit=unit, operands=operands, formula=formula)


def execute_tool(call: ToolCall, facts: list[Fact], cutoff: date, report_ids=(), *, compare_previous=False,
                 reduction=None, rate_delta=False, ordered_operands=False):
    plan = compile_calculation(call, "percentage_point_change" if rate_delta else reduction,
                               ordered_operands=ordered_operands)
    buckets = defaultdict(list)
    for fact in facts:
        if not report_ids or fact.document_id in report_ids:
            buckets[(fact.ticker, fact.fact_fy, fact.metric)].append(fact)
    nodes, missing = {}, []
    for index, target in enumerate(call.targets):
        operands = []
        for metric in plan.source_metrics:
            fact, error = select_fact(buckets[target.ticker, target.year, metric], cutoff)
            if fact:
                operands.append(fact)
            else:
                missing.append(f"{target.ticker} FY{target.year} {LABELS[metric]} · {error}")
        if len(operands) == len(plan.source_metrics):
            try:
                nodes[index] = annual_value(plan.metric, operands)
            except ValueError as exc:
                missing.append(f"{target.ticker} FY{target.year} · {exc}")
    values = list(nodes.values()) if plan.keep_annual else []
    for group in plan.groups:
        if not all(i in nodes for i in group):
            continue  # An absent operand is already recorded. Never average a subset.
        try:
            values.append(reduce_values(plan.reduction, [nodes[i] for i in group], cutoff, bool(report_ids)))
        except ValueError as exc:
            missing.append(str(exc))
    previous = None
    if compare_previous and call.operation == "lookup" and len(call.targets) == len(values) == 1 and len(call.metrics) == 1:
        current, = values[0].operands
        previous = comparative_fact(current, buckets[current.ticker, current.fact_fy - 1, current.metric], cutoff)
    return Receipt(values=values, missing=missing, previous=previous)


def valid_receipt(call, receipt, cutoff, report_ids=(), *, compare_previous=False, reduction=None, rate_delta=False, ordered_operands=False):
    """Recompute delivered values from the worker's source facts and assigned scope."""
    if receipt.error_code and (receipt.values or receipt.previous):
        return False
    facts = [fact for value in receipt.values for fact in value.operands]
    if receipt.previous:
        facts.append(receipt.previous)
    expected = execute_tool(call, facts, cutoff, report_ids, compare_previous=compare_previous,
                            reduction=reduction, rate_delta=rate_delta, ordered_operands=ordered_operands)
    return expected.values == receipt.values and expected.previous == receipt.previous and (
        bool(receipt.error_code or receipt.missing) or not expected.missing
    )


def display_unit(receipt, usd_billions=False):
    units = {value.unit for value in receipt.values}
    if units == {"percentage_points"}:
        return "percentage_points"
    if units == {"%", "percentage_points"}:
        return "percent"
    if len(units) != 1:
        return None
    unit, = units
    return "percent" if unit == "%" else f"{unit} {'billions' if usd_billions and unit == 'USD' else 'millions'}"


def render_cash_flow_bridge(receipt, *, usd_billions=False):
    if receipt.error_code or receipt.missing or len(receipt.values) != 2 or any(
        tuple(operand.metric for operand in value.operands) != Formula["fcf"] for value in receipt.values
    ):
        return None
    older, newer = sorted(receipt.values, key=lambda value: value.operands[0].fact_fy)
    old_cash, old_ppe = older.operands
    cash, ppe = newer.operands
    if (
        old_cash.ticker != cash.ticker or older.unit != newer.unit
        or cash.fact_fy != old_cash.fact_fy + 1 or cash.start != old_cash.end + timedelta(days=1)
    ):
        return None
    deltas = {
        LABELS["operating_cash_flow"]: cash.value - old_cash.value,
        LABELS["cash_ppe"]: ppe.value - old_ppe.value,
        LABELS["fcf"]: newer.value - older.value,
    }
    scale, unit = (-9, "十亿") if usd_billions and newer.unit == "USD" else (-6, "百万")
    changes = "、".join(f"{label} {value.scaleb(scale):+,f}" for label, value in deltas.items())
    direction = "增加" if newer.value > older.value else "减少" if newer.value < older.value else "持平"
    return f"FY{cash.fact_fy} 较 FY{old_cash.fact_fy} 的自由现金流代理值{direction}（{unit} {newer.unit}）。{changes}。"


def input_amount(node, usd_billions):
    target = node.target
    if node.unit == "%":
        value = f"{node.value:.2f}%"
    else:
        scale, unit = (-9, "十亿") if usd_billions and node.unit == "USD" else (-6, "百万")
        value = f"{node.value.scaleb(scale).normalize():,f} {unit} {node.unit}"
    return f"{target.ticker} FY{target.year} 为 {value}"


@dataclass(frozen=True)
class RowDisplay:
    show_inputs: bool = False
    result_only: bool = False
    order_only: bool = False
    compared_issuers: bool = False


def render_receipt(receipt, *, usd_billions=False, compared_issuers=False, show_report=False,
                   show_yoy_amounts=False, display=None):
    lines = []
    if display is None:
        display = [RowDisplay(compared_issuers=compared_issuers)] * len(receipt.values)
    for row, view in zip(receipt.values, display, strict=True):
        sources = " ".join(
            f"[{fact.ticker} FY{fact.fact_fy} · {LABELS[fact.metric]}"
            + (f" · FY{fact.report_fy} {fact.form} 比较列" if show_report and fact.fact_fy != fact.report_fy else "")
            + "]"
            f"({fact.source_url}#{fact.anchor})"
            for fact in row.operands
        )
        scope = " / ".join(dict.fromkeys(f"{fact.ticker} FY{fact.fact_fy}" for fact in row.operands))
        detail = ""
        if view.show_inputs and row.inputs:
            detail = "、".join(input_amount(node, usd_billions) for node in row.inputs) + "。"
        if row.unit == "percentage_points":
            newer, older = row.operands[0], row.operands[-1]
            label = LABELS[row.metric].removeprefix("合并")
            if newer.ticker != older.ticker:
                high, low = (newer, older) if row.value >= 0 else (older, newer)
                comparison = (f"{high.ticker} FY{high.fact_fy} 比 {low.ticker} FY{low.fact_fy} "
                              f"高 **{abs(row.value):.2f} 个百分点**" if row.value else f"两家合并{label}相同")
                lines.append(f"{comparison}（按未舍入{label}比较）。{detail}{sources}")
                continue
            lines.append(f"{newer.ticker} FY{newer.fact_fy} 较 FY{older.fact_fy} 的{label}变动为 "
                         f"**{row.value:+.2f} 个百分点**。{detail}{sources}")
            continue
        billions = usd_billions and row.unit == "USD"
        scale, unit = (-9, "十亿") if billions else (-6, "百万")
        if row.unit == "%":
            value = f"{row.value:.2f}%"
        else:
            value = f"{row.value.scaleb(scale):,f} {unit} {row.unit}"
        if row.reduction == "average" and row.unit != "%":
            value = f"{row.value.scaleb(scale):,.2f} {unit} {row.unit}"
        name = row.name
        formula = f"（{row.formula}）" if row.formula != "filed_value" else ""
        operands = detail
        if row.unit == "%" and not row.reduction and is_rate(row.metric):
            profit, revenue = (fact.value.scaleb(-6).normalize() for fact in row.operands)
            label = LABELS[row.operands[0].metric].removeprefix("合并")
            formula = f"（{label} {profit:,f} ÷ 营收 {revenue:,f} × 100%，金额为百万 {row.operands[0].currency}）"
        if row.reduction == "average":
            formula = f"（{len(row.inputs)} 个财年的数值等权平均）"
        if row.reduction == "yoy":
            name = LABELS[row.metric] + name
            formula = "（本期与上期的差额 ÷ 上期 × 100%）"
            if show_yoy_amounts:
                operands = "、".join(input_amount(x, usd_billions) for x in row.inputs) + "。"
        if tuple(fact.metric for fact in row.operands) == Formula["fcf"]:
            cash, purchase = row.operands
            formula = f"（经营现金流 {cash.value.scaleb(scale):,f} − 现金购置 {purchase.value.scaleb(scale):,f}）"
        if row.reduction == "difference" and row.metric in DERIVED:
            a, b = (v.target for v in row.inputs)
            direction = {"increase": "增加", "decrease": "减少", "unchanged": "持平"}.get(row.direction, "差额")
            lines.append(f"{a.ticker} FY{a.year} 较 {b.ticker} FY{b.year} 的{LABELS[row.metric]}{direction}"
                         f" **{row.value.scaleb(scale).normalize():+,f} {unit} {row.unit}**。{detail}{sources}")
            continue
        if row.reduction == "difference":
            a, b = row.operands
            name = f"{LABELS[a.metric]}差额"
            if view.result_only and not view.order_only:
                lines.append(f"{a.ticker} FY{a.fact_fy} − {b.ticker} FY{b.fact_fy} {name}"
                             f" **{row.value.scaleb(scale):+,f} {unit} {row.unit}**。{sources}")
                continue
            formula = ""
            if a.ticker == b.ticker and a.fact_fy > b.fact_fy:
                change = (
                    f"{'增加' if row.value > 0 else '减少'} **{abs(row.value).scaleb(scale):,f} {unit} {row.unit}**"
                    if row.value else f"持平（{unit} {row.unit}）"
                )
                lines.append(
                    f"{a.ticker} {LABELS[a.metric]}从 FY{b.fact_fy} 的 {b.value.scaleb(scale):,f} "
                    f"变为 FY{a.fact_fy} 的 {a.value.scaleb(scale):,f}，{change}。{sources}"
                )
                continue
            operands = (
                f" {a.ticker} FY{a.fact_fy} 为 {a.value.scaleb(scale):,f} {unit} {a.currency}，"
                f"{b.ticker} FY{b.fact_fy} 为 {b.value.scaleb(scale):,f} {unit} {b.currency}。"
            )
            if view.order_only and a.ticker != b.ticker:
                low, high = [
                    f"{fact.ticker} {fact.value.scaleb(scale).normalize():,f} {unit} {fact.currency}"
                    if view.show_inputs else fact.ticker
                    for fact in ((b, a) if row.value > 0 else (a, b))
                ]
                order = f"{low} 较低，{high} 较高" if row.value else f"{low} 与 {high} 持平"
                lines.append(f"FY{a.fact_fy} {LABELS[a.metric]}，{order}。 {sources}")
                continue
            if view.compared_issuers and a.ticker != b.ticker:
                direction = "两者持平" if not row.value else f"{a.ticker if row.value > 0 else b.ticker} 较高"
                gap = f"，相差 **{abs(row.value).scaleb(scale):,f} {unit} {row.unit}**" if row.value else ""
                lines.append(f"{direction}{gap}。{operands.strip()} {sources}")
                continue
        lines.append(f"{scope} {name} **{value}**{formula}。{operands}{sources}")
    if prior := receipt.previous:
        current, = receipt.values
        direction = "增加" if current.value > prior.value else "减少" if current.value < prior.value else "持平"
        lines.append(
            f"按同一份年报的比较列，{current.name}较 FY{prior.fact_fy}{direction}。"
            f"[FY{prior.fact_fy} · {current.name}]({prior.source_url}#{prior.anchor})"
        )
    dates = sorted({(fact.ticker, fact.fact_fy, fact.end) for row in receipt.values for fact in row.operands})
    if len({frozenset(end for name, _, end in dates if name == ticker) for ticker, _, _ in dates}) > 1:
        cutoffs = "、".join(f"{ticker} FY{year} 截至 {end.isoformat()}" for ticker, year, end in dates)
        lines.append(f"各公司财年结束日：{cutoffs}。")
    if receipt.missing:
        gaps = []
        for missing in receipt.missing:
            item, _, reason = missing.rpartition(" · ")
            gaps.append(f"{item}（{MISSING_REASONS.get(reason, '财务口径尚未核实')}）" if item else "所需计算口径")
        lines.append("当前财报范围内无法核实：" + "；".join(gaps) + "。")
    if usd_billions and any(row.unit not in {"USD", "%", "percentage_points"} for row in receipt.values):
        lines.append("原披露币种为非美元。以下金额采用原币种口径。")
    if receipt.error_code == "financial_data_timeout":
        lines.append("财务查表超时，本轮未能核实所问金额。")
    elif receipt.error_code:
        lines.append("财务查表暂不可用。")
    return "\n\n".join(lines)
