"""Planning-only diagnostics. Labels never enter the inference function."""

from collections import Counter
from datetime import date
from typing import Literal

from finrag.agent.planner import Contract
from finrag.financial.planning import Observation
from finrag.financial.staged import Calculation


class ExpectedPlan(Contract):
    route: Literal["data", "research", "mixed", "clarify", "unsupported"]
    targets: list[tuple[str, int, int]]  # issuer, report FY, fact FY
    as_of: date
    explicit_date: bool = False
    calculation: Calculation | None = None
    subject: Literal["independent", "all", "higher", "lower"] | None = None
    history: tuple[str, ...] = ()
    save: bool = False


def handoff_intact(actual: Observation) -> bool:
    """Check the actual executable payload independently of model field accuracy."""
    plan, scope, assignment = actual.compiled, actual.scope, actual.assignment
    if not (actual.status == "compiled" and plan and scope and assignment and plan.strict_filing):
        return False
    pins = {b.pin.document_id: b.pin for b in scope.targets}
    history = tuple(dict.fromkeys(b.history_turn for b in scope.targets if b.history_turn))
    if (plan.as_of != scope.cutoff or plan.report_document_ids != tuple(pins)
            or plan.history_source_turn_ids != history):
        return False
    data = assignment.data
    if not data:
        return not plan.financial and not plan.deliveries and actual.route == "research"
    if not plan.financial or len(plan.deliveries) != 1:
        return False
    delivery, = plan.deliveries
    call = plan.financial
    return (delivery.metric == call.metric == data.metric
            and delivery.operation == call.operation == data.operation
            and delivery.unit == data.unit and plan.usd_billions == (data.unit == "usd_billions")
            and list(delivery.targets) == call.targets == [b.target for b in scope.targets]
            and delivery.filings == tuple(pins.values()))


def score_plan(expected: ExpectedPlan, actual: Observation) -> dict[str, bool]:
    if expected.route in ("clarify", "unsupported"):
        return {"decision": actual.status == expected.route}
    bound = actual.scope
    targets = [(t.target.ticker, t.company.report_years[0], t.target.year) for t in bound.targets] if bound else []
    history = {t.history_turn for t in bound.targets if t.history_turn} if bound else set()
    checks = {
        "issuer": {v[0] for v in targets} == {v[0] for v in expected.targets},
        "periods": Counter(targets) == Counter(expected.targets),
        "cutoff": bool(bound and bound.cutoff == expected.as_of
                       and (bound.cutoff_source == "current") == expected.explicit_date),
        "history": bool(bound and history == set(expected.history)),
        "memory": bool(bound and bound.save_baseline == expected.save),
        "requirements": bool(bound and bool(bound.amount) == bool(expected.calculation)
                             and bool(bound.explanation) == bool(expected.subject)),
        "executable": actual.status == "compiled",
        "handoff": handoff_intact(actual),
        "route": actual.route == expected.route,
    }
    if expected.calculation:
        calc = actual.assignment.data if actual.assignment else None
        for key in ("metric", "operation", "unit"):
            checks[key] = bool(calc and getattr(calc, key) == getattr(expected.calculation, key))
        if expected.calculation.operation in ("difference", "yoy", "percentage_point_change"):
            checks["order"] = targets == expected.targets
    if expected.subject:
        checks["dependency"] = actual.subject == expected.subject
    return checks


def plan_signature(actual: Observation) -> tuple:
    """Compare execution semantics across samples, ignoring wording and unordered lookups."""
    if not actual.scope or actual.status != "compiled":
        return actual.status, actual.reason
    bound = actual.scope
    data = actual.assignment.data
    operands = [(t.target.ticker, t.pin.document_id, t.target.year, t.history_turn) for t in bound.targets]
    if not data or data.operation in ("average", "lookup"):
        operands.sort()
    return (actual.status, actual.route, actual.subject, bound.cutoff, bound.cutoff_source,
            tuple(operands), bound.save_baseline, bound.excluded_tickers,
            (data.metric, data.operation, data.unit) if data else None)
