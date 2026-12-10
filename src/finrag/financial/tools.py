"""Bounded financial lookup and versioned Decimal calculations."""

from collections import defaultdict
from datetime import date
from decimal import Decimal, localcontext
from typing import Literal

from pydantic import Field, model_validator

from finrag.agent.planner import Contract
from finrag.financial.facts import Fact, Metric

Operation = Literal["lookup", "difference", "yoy", "gross_margin", "fcf"]
Formula = {"gross_margin": ("gross_profit", "revenue"), "fcf": ("operating_cash_flow", "cash_ppe")}
LABELS = {
    "revenue": "合并营收", "gross_profit": "合并毛利", "net_income": "合并净利润",
    "operating_cash_flow": "经营现金流", "cash_ppe": "现金购建固定资产支出", "inventory": "期末库存",
    "gross_margin": "合并毛利率", "fcf": "自由现金流代理值", "yoy": "同比", "difference": "差额",
}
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
    metric: Metric | None = None
    targets: list[Target] = Field(min_length=1, max_length=6)

    @model_validator(mode="after")
    def operands_match(self):
        keys = {(t.ticker, t.year) for t in self.targets}
        if len(keys) != len(self.targets):
            raise ValueError("duplicate_financial_targets")
        if (self.metric is None) != (self.operation in Formula):
            raise ValueError("financial_metric_required_or_not_applicable")
        if self.operation in {"difference", "yoy"} and len(self.targets) != 2:
            raise ValueError("financial_comparison_requires_two_targets")
        if self.operation == "yoy":
            current, previous = self.targets
            if current.ticker != previous.ticker or current.year != previous.year + 1:
                raise ValueError("yoy_requires_consecutive_same_issuer")
        return self

    @property
    def metrics(self):
        return Formula.get(self.operation, (self.metric,))


class Computation(Contract):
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


def derive(call, operands):
    base = operands[0]
    if call.operation == "lookup":
        return Computation(name=LABELS[base.metric], value=base.value, unit=base.currency,
                           operands=operands, formula="filed_value")
    a, b = operands
    if a.currency != b.currency:
        raise ValueError("incompatible_currency")
    if call.operation in Formula and (
        a.ticker != b.ticker or a.start != b.start or a.end != b.end or a.accession != b.accession
    ):
        raise ValueError("incompatible_period_or_filing")
    if call.operation == "difference" and a.ticker != b.ticker and a.fact_fy != b.fact_fy:
        raise ValueError("cross_issuer_difference_requires_same_fiscal_label")
    with localcontext() as ctx:
        ctx.prec = 38
        if call.operation == "difference":
            value, unit, formula = a.value - b.value, a.currency, "A − B"
        elif call.operation in {"yoy", "gross_margin"}:
            if b.value <= 0:
                raise ValueError("nonpositive_ratio_denominator")
            numerator = a.value - b.value if call.operation == "yoy" else a.value
            value, unit = numerator / b.value * 100, "%"
            formula = "(current − previous) / previous × 100" if call.operation == "yoy" else "gross profit / revenue × 100"
        else:
            if b.value < 0:
                raise ValueError("unexpected_ppe_outflow_sign")
            value, unit, formula = a.value - b.value, a.currency, "operating cash flow − cash PPE purchases"
    return Computation(name=LABELS[call.operation], value=value, unit=unit, operands=operands, formula=formula)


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


def execute_tool(call: ToolCall, facts: list[Fact], cutoff: date, report_ids=(), *, compare_previous=False):
    buckets = defaultdict(list)
    for fact in facts:
        if not report_ids or fact.document_id in report_ids:
            buckets[(fact.ticker, fact.fact_fy, fact.metric)].append(fact)
    values, missing = [], []
    all_operands = []
    for target in call.targets:
        operands = []
        for metric in call.metrics:
            fact, error = select_fact(buckets[target.ticker, target.year, metric], cutoff)
            if fact:
                operands.append(fact)
            else:
                missing.append(f"{target.ticker} FY{target.year} {LABELS[metric]} · {error}")
        if len(operands) == len(call.metrics):
            all_operands.extend(operands)
            if call.operation not in {"difference", "yoy"}:
                try:
                    values.append(derive(call, operands))
                except ValueError as exc:
                    missing.append(f"{target.ticker} FY{target.year} · {exc}")
    if call.operation in {"difference", "yoy"} and len(all_operands) == 2:
        try:
            values.append(derive(call, all_operands))
        except ValueError as exc:
            missing.append(str(exc))
    previous = None
    if compare_previous and call.operation == "lookup" and len(call.targets) == len(values) == 1:
        current, = values[0].operands
        previous = comparative_fact(current, buckets[current.ticker, current.fact_fy - 1, current.metric], cutoff)
    return Receipt(values=values, missing=missing, previous=previous)


def valid_receipt(call, receipt, cutoff, report_ids=(), *, compare_previous=False):
    """Recompute delivered values from the worker's source facts and assigned scope."""
    if receipt.error_code and (receipt.values or receipt.previous):
        return False
    facts = [fact for value in receipt.values for fact in value.operands]
    if receipt.previous:
        facts.append(receipt.previous)
    expected = execute_tool(call, facts, cutoff, report_ids, compare_previous=compare_previous)
    return expected.values == receipt.values and expected.previous == receipt.previous and (
        bool(receipt.error_code or receipt.missing) or not expected.missing
    )


def display_unit(receipt, usd_billions=False):
    units = {value.unit for value in receipt.values}
    if len(units) != 1:
        return None
    unit, = units
    return "percent" if unit == "%" else f"{unit} {'billions' if usd_billions and unit == 'USD' else 'millions'}"


def render_receipt(receipt, *, usd_billions=False):
    lines = []
    for row in receipt.values:
        sources = " ".join(
            f"[{fact.ticker} FY{fact.fact_fy} · {LABELS[fact.metric]}]"
            f"({fact.source_url}#{fact.anchor})"
            for fact in row.operands
        )
        scope = " / ".join(dict.fromkeys(f"{fact.ticker} FY{fact.fact_fy}" for fact in row.operands))
        billions = usd_billions and row.unit == "USD"
        scale, unit = (-9, "十亿") if billions else (-6, "百万")
        if row.unit == "%":
            value = f"{row.value:.2f}%"
        else:
            value = f"{row.value.scaleb(scale):,f} {unit} {row.unit}"
        name = row.name
        formula = f"（{row.formula}）" if row.formula != "filed_value" else ""
        operands = ""
        if row.formula == "A − B":
            a, b = row.operands
            name = f"{LABELS[a.metric]}差额"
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
        lines.append(f"{scope} {name} **{value}**{formula}。{operands}{sources}")
    if prior := receipt.previous:
        current, = receipt.values
        direction = "增加" if current.value > prior.value else "减少" if current.value < prior.value else "持平"
        lines.append(
            f"按同一份年报的比较列，{current.name}较 FY{prior.fact_fy}{direction}。"
            f"[FY{prior.fact_fy} · {current.name}]({prior.source_url}#{prior.anchor})"
        )
    dates = sorted({(fact.ticker, fact.fact_fy, fact.end) for row in receipt.values for fact in row.operands})
    if len({ticker for ticker, _, _ in dates}) > 1 and len({end for _, _, end in dates}) > 1:
        cutoffs = "、".join(f"{ticker} FY{year} 截至 {end.isoformat()}" for ticker, year, end in dates)
        lines.append(f"各公司财年结束日：{cutoffs}。")
    if receipt.missing:
        gaps = []
        for missing in receipt.missing:
            item, _, reason = missing.rpartition(" · ")
            gaps.append(f"{item}（{MISSING_REASONS.get(reason, '财务口径尚未核实')}）" if item else "所需计算口径")
        lines.append("当前财报范围内无法核实：" + "；".join(gaps) + "。")
    if usd_billions and any(row.unit not in {"USD", "%"} for row in receipt.values):
        lines.append("原披露币种为非美元。以下金额采用原币种口径。")
    if receipt.error_code == "financial_data_timeout":
        lines.append("财务查表超时，本轮未能核实所问金额。")
    elif receipt.error_code:
        lines.append("财务查表暂不可用。")
    return "\n\n".join(lines)
