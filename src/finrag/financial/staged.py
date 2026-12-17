"""One verified worker graph for injected replies and opt-in live openings."""

from dataclasses import replace
from datetime import date
from functools import lru_cache
from typing import Annotated, Literal

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from pydantic import Field, ValidationError

from finrag.agent.conversation_cutoff import DATE, NAMED_DATE, CutoffDecision, numeric_date
from finrag.agent.planner import (
    Catalog,
    CompanyScope,
    Contract,
    Need,
    Plan,
    PlanRejected,
    Request,
    Task,
    TemporalScope,
    validate_plan,
)
from finrag.agent.scope import (
    FACT_YEAR,
    alias_spans,
    explicit_fiscal_years,
    literal_versions,
    normalized_forms,
)
from finrag.agent.state import ComparisonBasis, Outcome, PendingClarification, TurnResult
from finrag.financial.delivery import FilingPin, FinancialDelivery
from finrag.financial.explanation import (
    CITATION,
    ExplanationHandoff,
    explanation_sentences,
    project_source_quotes,
)
from finrag.financial.supervisor_skill import Delegation
from finrag.financial.tools import AnnualMetric, Reduction, Target, ToolCall, is_rate
from finrag.financial.workflow import (
    State,
    SupervisorPlan,
    Work,
    connect_workers,
    explanation_gap_notes,
    verified_order,
    verified_report_sources,
    with_verified_order,
    write_evidence,
)

Year = Annotated[int, Field(strict=True, ge=1900, le=9999)]
Quote = Annotated[str, Field(min_length=1, max_length=700)]


class Subject(Contract):
    mention: Quote | None = None
    history_turn: str | None = Field(default=None, min_length=1, max_length=64)
    report_fy: Year
    fact_fy: Year


class Understanding(Contract):
    targets: list[Subject] = Field(default_factory=list, max_length=6)
    excluded: list[Quote] = Field(default_factory=list, max_length=6)
    cutoff: date | None = None
    amount: Quote | None = None
    explanation: Quote | None = None
    clarification: Quote | None = None
    save_quote: Quote | None = None

    def needs_clarification(self, question: str, tasks=None) -> bool:
        """An excerpt can explain a question. It cannot authorize work or change scope."""
        if self.clarification is None:
            return False
        if (not self.clarification.strip() or self.targets or self.cutoff or self.save_quote
                or (tasks and (tasks.data or tasks.research or tasks.unsupported))):
            raise PlanRejected("contradictory_clarification")
        for excerpt in (self.amount, self.explanation):
            if excerpt is not None and (not excerpt.strip() or excerpt not in question):
                raise PlanRejected("ungrounded_requirement")
        return True


class Calculation(Contract):
    metric: AnnualMetric
    operation: Literal["lookup", "annual_difference"] | Reduction
    unit: Literal["source", "usd_billions", "percent", "percentage_points"]


class Disclosure(Contract):
    query: Quote
    subject: Literal["independent", "all", "lower", "higher"]


class Assignment(Contract):
    data: Calculation | None = None
    research: Disclosure | None = None
    unsupported: Quote | None = None


def expand_operands(
    proposal: Understanding, tasks: Assignment, *, defer_comparison=False,
) -> tuple[Understanding, Assignment]:
    """Preserve the proposed minuend. A second operand must be unique and source-bound."""
    data, targets = tasks.data, proposal.targets
    if not data or data.operation in ("lookup", "average"):
        return proposal, tasks
    if len(targets) == 1:
        current = targets[0]
        if data.operation in ("annual_difference", "yoy"):
            other = current.fact_fy - 1
        else:
            # Use only the literal amount request, never report labels, dates or other tasks.
            facts = explicit_fiscal_years(proposal.amount or "")
            if len(facts) != 2 or current.fact_fy not in facts:
                if defer_comparison:
                    # Bind shared provenance first. The compiler still enforces arity.
                    return proposal, tasks
                raise PlanRejected("comparison_requires_two_operands")
            other, = facts - {current.fact_fy}
        previous = Subject.model_validate({**current.model_dump(), "fact_fy": other})
        proposal = proposal.model_copy(update={"targets": [current, previous]})
    if data.operation == "annual_difference":
        if len(proposal.targets) != 2:
            raise PlanRejected("invalid_annual_pair")
        current, previous = proposal.targets
        if (current.fact_fy != previous.fact_fy + 1
                or current.report_fy != previous.report_fy
                or (current.mention, current.history_turn) != (previous.mention, previous.history_turn)):
            raise PlanRejected("invalid_annual_pair")
        tasks = tasks.model_copy(update={"data": data.model_copy(update={"operation": "difference"})})
    return proposal, tasks


class BoundTarget(Contract):
    target: Target
    company: CompanyScope
    pin: FilingPin
    history_turn: str | None


class Scope(Contract):
    cutoff: date
    cutoff_source: Literal["current", "session"]
    targets: list[BoundTarget]
    amount: str | None
    explanation: str | None
    save_baseline: bool
    excluded_tickers: tuple[str, ...] = ()
    disclosure_years: tuple[int, ...] = ()


def _years(text):
    return {int(m[1] or m[2]) + (2000 if len(m[1] or m[2]) == 2 else 0) for m in FACT_YEAR.finditer(text)}


def _active_scope(question, excluded, catalog, cutoff):
    """Remove only grounded, unambiguous scope exclusions. Never remove a date or a requirement."""
    active = question
    for span in excluded:
        if not span.strip() or active.count(span) != 1 or span == question:
            raise PlanRejected("invalid_exclusion")
        # A grounded metric or style exclusion has no authority to change issuer or period.
        if _years(span) or catalog.mentions(span):
            active = active.replace(span, " ", 1)
    blocked = catalog.explicit_exclusions(question, cutoff) | (catalog.mentions(question) - catalog.mentions(active))
    return active, blocked


def resolve_scope(proposal: Understanding, request: Request, context, catalog: Catalog, *, members=False) -> Scope:
    """Bind once. The request's trusted ceiling is never a candidate user utterance."""
    q = request.question
    cutoff = proposal.cutoff or request.as_of
    fixed = request.confirmed_context or {}
    dates = {tuple(map(int, m.groups())) for m in DATE.finditer(NAMED_DATE.sub(numeric_date, q))}
    if proposal.cutoff and (cutoff.year, cutoff.month, cutoff.day) not in dates:
        raise PlanRejected("unquoted_cutoff")
    if dates and (not proposal.cutoff or len(dates) != 1):
        raise PlanRejected("unresolved_date_role")
    if cutoff > request.as_of or (context.cutoff_locked and cutoff != request.as_of):
        raise PlanRejected("cutoff_conflict")
    if fixed.get("as_of") and str(fixed["as_of"]) != str(cutoff):
        raise PlanRejected("confirmed_cutoff_conflict")
    if not proposal.targets or not (proposal.amount or proposal.explanation):
        raise PlanRejected("missing_scope")
    for quote in (proposal.amount, proposal.explanation, proposal.save_quote):
        if quote is not None and (not quote.strip() or quote not in q):
            raise PlanRejected("ungrounded_requirement")
    exclusions = proposal.excluded
    if members:
        # A copied historical style instruction cannot change the current scope.
        # Preserve all issuer and year constraints, even when invalid.
        exclusions = [s for s in exclusions if s in q or _years(s) or catalog.mentions(s)
                      or not any(s in u.question for u in context.recent_users)]
    active, excluded = _active_scope(q, exclusions, catalog, cutoff)
    if any(quote and quote in span for span in proposal.excluded
           for quote in (proposal.amount, proposal.explanation, proposal.save_quote)):
        raise PlanRejected("requirement_excluded")
    turns = [*context.recent_users, *([context.archived_user] if context.archived_user else [])]
    if members and getattr(context, "saved_origin", None):
        turns.append(context.saved_origin)
    bound = []
    for item in proposal.targets:
        if bool(item.mention) == bool(item.history_turn):
            raise PlanRejected("require_one_issuer_source")
        mention = item.mention
        origin = item.history_turn
        if origin:
            if members:
                from finrag.financial.short_dialogue import member_ref
                origin, ticker, year = member_ref(item, turns, active, catalog, proposal.targets)
            else:
                history = [t for t in turns if t.turn_id == origin]
                if len(history) != 1 or len(history[0].verified_filings) != 1:
                    raise PlanRejected("unresolved_history")
                ticker, year = history[0].verified_filings[0]
            if (context.required_history_turn_id and context.required_history_turn_id != origin
                    or context.history_ticker and context.history_ticker != ticker):
                raise PlanRejected("history_source_conflict")
            if item.report_fy != year:
                raise PlanRejected("history_filing_changed")
        else:
            matches = catalog.mentions(mention)
            if len(matches) != 1:
                raise PlanRejected("unresolved_issuer")
            ticker, = matches
            if members and mention == ticker:
                # A canonical ID alone cannot establish provenance. Bind the literal
                # alias from this request, without using history or business names.
                visible = catalog.issuer_text(active, cutoff)
                mention = next((visible[a:b] for a, b, owner in alias_spans(visible, catalog.companies)
                                if owner == ticker and catalog.mentions(visible[a:b]) == matches), None)
            if not mention or mention not in q:
                raise PlanRejected("unresolved_issuer")
        if item.fact_fy > item.report_fy:
            raise PlanRejected("future_column")
        docs = [d for d in catalog.by_company_year.get((ticker, item.report_fy), ())
                if d.form == "10-K" and d.filed_at <= str(cutoff)]
        if len(docs) != 1:
            raise PlanRejected("unavailable_or_ambiguous_filing")
        doc, = docs
        if (request._source_documents is not None and doc.id not in request._source_documents
                or fixed.get("report_document_id") not in (None, doc.id)):
            raise PlanRejected("filing_outside_scope")
        bound.append(BoundTarget(
            target=Target(ticker=ticker, year=item.fact_fy),
            company=CompanyScope(ticker=ticker, source_mention=mention or ticker,
                                 report_years=[item.report_fy]),
            pin=FilingPin(document_id=doc.id, accession=doc.accession), history_turn=origin,
        ))
    if members:
        # This path can bind original 10-Ks only, even on a historical retry.
        reports = {(b.target.ticker, b.company.report_years[0]) for b in bound}
        forms, blocked, _ = literal_versions(normalized_forms(q), catalog.companies, reports)
        if (any("10-K/A" in versions for versions in forms.values())
                or any("10-K" in blocked.get(year, ()) for _, year in reports)):
            raise PlanRejected("unsupported_filing_version")
    # Guard explicit fiscal labels without assigning them semantic roles a second time.
    if context.required_history_turn_id and not any(b.history_turn == context.required_history_turn_id for b in bound):
        raise PlanRejected("required_history_lost")
    named = _years(active)
    years = {b.target.year for b in bound} | {b.company.report_years[0] for b in bound}
    if (_years(q) - named) & years:
        raise PlanRejected("excluded_report_selected")
    disclosure_years = named - years
    # An explanation may compare several periods within one pinned report.
    if disclosure_years and not (
        members and not proposal.amount and proposal.explanation
        and disclosure_years <= explicit_fiscal_years(proposal.explanation)
        and max(named) <= min(b.company.report_years[0] for b in bound)
    ):
        raise PlanRejected("explicit_year_lost")
    tickers = {b.target.ticker for b in bound}
    confirmed = {r["ticker"]: r["report_years"] for r in fixed.get("companies") or []}
    if fixed.get("ticker"):
        confirmed.setdefault(fixed["ticker"], fixed.get("report_years") or [])
    if (confirmed and set(confirmed) != tickers or tickers.intersection(fixed.get("excluded_tickers", ()))
            or catalog.mentions(active) - tickers - excluded or tickers & excluded):
        raise PlanRejected("issuer_scope_conflict")
    for ticker in tickers:
        years = {b.company.report_years[0] for b in bound if b.target.ticker == ticker}
        if fixed.get("report_years") and years != set(fixed["report_years"]):
            raise PlanRejected("confirmed_year_changed")
        if len(years) > 1 or confirmed.get(ticker) and years != set(confirmed[ticker]):
            raise PlanRejected("ambiguous_or_conflicting_edition")
    return Scope(cutoff=cutoff, cutoff_source="current" if proposal.cutoff else "session",
                 targets=bound, amount=proposal.amount, explanation=proposal.explanation,
                 save_baseline=bool(proposal.save_quote), excluded_tickers=tuple(sorted(excluded)),
                 disclosure_years=tuple(sorted(disclosure_years)))


def research_plan(scope, disclosure, request, catalog, config):
    companies = {b.company.ticker: b.company for b in scope.targets}
    need = Need(id="explanation", description=disclosure.query, source_quote=scope.explanation)
    task = Task(id="search", need_ids=[need.id], tickers=list(companies),
                dense_queries=[disclosure.query], keywords=[disclosure.query])
    period = ", ".join(f"{t} FY{c.report_years[0]}" for t, c in companies.items())
    plan = Plan(action="retrieve", as_of=scope.cutoff, companies=list(companies.values()),
                excluded_tickers=list(scope.excluded_tickers),
                period_basis="report_fy", period_interpretation=period, tasks=[task], needs=[need],
                temporal_scope=TemporalScope(analysis_period=period, source="user_question",
                                             source_quote=scope.explanation, rationale="Verified annual scope"))
    inherited = " ".join(b.target.ticker for b in scope.targets if b.history_turn)
    if set(scope.disclosure_years) - _years(disclosure.query):
        raise PlanRejected("explicit_year_lost")
    return validate_plan(plan, request, catalog, config, require_temporal_scope=True,
                         inherited_provenance=inherited)


class InvalidCalculation(PlanRejected):
    """Only the numeric task failed, after the shared scope and research checks."""


def compile_assignment(scope, assignment, request, catalog, config, *, period_selection=False):
    """Generate all IDs, document pins and worker edges in code. No natural-language routing."""
    data, research = assignment.data, assignment.research
    if bool(data) != bool(scope.amount) or bool(research) != bool(scope.explanation):
        raise PlanRejected("requirement_mismatch")
    targets = [b.target for b in scope.targets]
    pins = tuple({b.pin.document_id: b.pin for b in scope.targets}.values())
    ids = tuple(pin.document_id for pin in pins)
    base = {
        "source": "supervisor_model", "reason": "staged_assignment", "as_of": scope.cutoff,
        "strict_filing": True, "report_document_ids": ids,
        "history_source_turn_ids": tuple(dict.fromkeys(b.history_turn for b in scope.targets if b.history_turn)),
    }
    if scope.save_baseline and (not data or data.operation != "lookup" or len(targets) != 1):
        raise PlanRejected("ambiguous_baseline")
    mode = research.subject if research else None
    selection = mode if mode in ("lower", "higher") else None
    if selection:
        issuers, years = {t.ticker for t in targets}, {t.year for t in targets}
        periods = period_selection and len(issuers) == len(ids) == 1 and len(years) == 2
        peers = len(issuers) == 2 and len(years) == 1 and data and not is_rate(data.metric)
        if not data or data.operation != "lookup" or len(targets) != 2 or not (peers or periods):
            raise PlanRejected("incompatible_selection")
    if research and not selection and len(ids) != 1:
        raise PlanRejected("multiple_research_pins_unsupported")
    if research and not data and mode != "independent":
        raise PlanRejected("missing_dependency")
    plan = research_plan(scope, research, request, catalog, config) if research else None
    if not data:
        return SupervisorPlan(**base), None, plan
    if data.operation in ("difference", "percentage_point_change") and len(targets) != 2:
        raise InvalidCalculation("comparison_requires_two_operands")
    try:
        call = ToolCall(metric=data.metric, operation=data.operation, targets=targets)
    except ValidationError as exc:
        raise InvalidCalculation("invalid_calculation_operands") from exc
    unit = ("percentage_points" if data.operation == "percentage_point_change" else
            "percent" if is_rate(data.metric) or data.operation == "yoy" else None)
    if (unit and unit != data.unit) or (not unit and data.unit not in ("source", "usd_billions")):
        raise InvalidCalculation("unit_mismatch")
    delivery = FinancialDelivery(need_id="amount", metric=data.metric, operation=data.operation,
                                 targets=tuple(targets), unit=data.unit, filings=pins,
                                 ordered_operands=data.operation in ("difference", "percentage_point_change"))
    handoff = ExplanationHandoff(plan, {"explanation": frozenset(ids)}, {"explanation": ()},
                                 metric=data.metric) if plan else None
    delegate = Delegation(task=call, need_ids=(delivery.need_id,), report_ids=ids, research=handoff,
                          depends_on_data=mode not in (None, "independent"), usd_billions=data.unit == "usd_billions",
                          objective=scope.amount, alternate=None, deliveries=(delivery,),
                          strict_filing=True, select_peer=selection, select_period=bool(selection and len(ids) == 1))
    return SupervisorPlan(**base, financial=call, explanation=scope.explanation, deliveries=(delivery,),
                          usd_billions=delegate.usd_billions), delegate, plan


class StagedState(State, total=False):
    short_dialogue: bool
    independently_requested: bool
    data_gap: str
    adaptive: bool
    reviewed: bool
    review_reply: dict | None
    scope_reply: dict
    task_reply: dict
    understanding: Understanding
    bound_scope: Scope
    assignment: Assignment


def _step(work, name, inputs, fn):
    work.control.check()
    with work.trace.stage(name, inputs) as span:
        try:
            update = fn()
        except (ValidationError, PlanRejected) as exc:
            reason = "invalid_structure" if isinstance(exc, ValidationError) else str(exc)
            update = {"result": TurnResult(outcome=Outcome.INVALID, error_code=reason)}
        span["outputs"] = {key: value.model_dump(mode="json", exclude_none=True)
                           for key, value in update.items() if isinstance(value, Contract)}
        if "data_gap" in update:
            span["outputs"]["data_gap"] = update["data_gap"]
        span["state_after"] = span["outputs"]
        return update


def ask_user(work, question):
    pending = PendingClarification(
        id=f"clarify-{work.turn.id}"[:64], originating_turn_id=work.turn.id,
        scope_revision=work.turn.sequence, unresolved_fields=["scope"], question=question,
    )
    return TurnResult(outcome=Outcome.CLARIFY, answer=question, route="clarify", pending=pending,
                      pending_action="replace")


def understand(state: StagedState, runtime: Runtime[Work]):
    work = runtime.context

    def parse():
        if "scope_reply" in state:
            parsed = Understanding.model_validate(state["scope_reply"])
            tasks = Assignment.model_validate(state["task_reply"])
        else:
            from finrag.financial.planning import messages, parse_proposal, request_proposal
            from finrag.providers.traced import TracedModel

            context = work.prepared.planning_context
            if not context:
                raise PlanRejected("missing_session_context")
            payload = messages("combined", work.prepared.request, context, strict=True,
                               period_selection=state.get("short_dialogue", False))
            references = None
            if state.get("short_dialogue"):
                from finrag.financial.short_dialogue import (
                    TurnProposal,
                    conversation_messages,
                    expand_references,
                )
                payload, references = conversation_messages(payload, context, work.catalog)
            model = TracedModel(work.executor.legacy.model, work.trace)
            raw = request_proposal(model, payload, references=references)
            if references is not None:
                proposal = TurnProposal.model_validate_json(raw)
                if proposal.unsupported:
                    return {"result": proposal.limitation(work.prepared.request.question)}
                parsed, tasks = proposal.compile()
                parsed = expand_references(parsed, references)
            else:
                proposal = parse_proposal(raw)
                parsed, tasks = proposal.scope, proposal.tasks
        if parsed.needs_clarification(work.prepared.request.question, tasks):
            return {"result": ask_user(work, parsed.clarification)}
        parsed, tasks = expand_operands(parsed, tasks, defer_comparison=bool(state.get("adaptive")))
        return {"understanding": parsed, "assignment": tasks, "independently_requested": bool(
            state.get("adaptive") and tasks.data and tasks.research and tasks.research.subject == "independent"
        )}

    return _step(work, "understand", {"question": work.prepared.request.question}, parse)


def bind(state: StagedState, runtime: Runtime[Work]):
    work = runtime.context
    prepared = work.prepared

    def resolve():
        if prepared.cutoff and prepared.cutoff.needs_clarification:
            raise PlanRejected("unresolved_cutoff")
        if (prepared.cutoff and prepared.cutoff.effective != prepared.request.as_of
                and state["understanding"].cutoff != prepared.cutoff.effective):
            raise PlanRejected("confirmed_cutoff_conflict")
        if work.catalog is None:
            work.control.before_sql()
            work.catalog = work.executor.legacy.store.catalog()
        context = (prepared.planning_context if state.get("short_dialogue")
                   else with_verified_order(work, prepared.request, prepared.planning_context))
        if not context:
            raise PlanRejected("missing_session_context")
        scope = resolve_scope(state["understanding"], prepared.request, context, work.catalog,
                              members=state.get("short_dialogue", False))
        return {"bound_scope": scope}

    return _step(work, "resolve_scope", state["understanding"].model_dump(mode="json"), resolve)


def assign(state: StagedState, runtime: Runtime[Work]):
    work = runtime.context
    scope = state["bound_scope"]

    def compile_plan():
        proposal = state["assignment"]
        if proposal.unsupported:
            if proposal.data or proposal.research:
                raise PlanRejected("ambiguous_action")
            return {"result": TurnResult(outcome=Outcome.INSUFFICIENT, reason="unsupported_assignment")}
        prepared = work.prepared
        request = prepared.request.model_copy(update={"as_of": scope.cutoff})
        memory = prepared.planning_context
        if state.get("short_dialogue") and memory and memory.saved_origin:
            selected = [b for b in scope.targets if b.history_turn == memory.saved_origin.turn_id]
            if selected:
                basis = memory.comparison.basis
                if (not proposal.data or proposal.data.metric != basis.metric
                        or basis.base_fiscal_year not in {b.target.year for b in selected}
                        or any(b.pin.document_id != basis.source_document_id for b in selected)):
                    raise PlanRejected("saved_basis_mismatch")
        config = work.executor.legacy.config.pipeline
        gap = {}
        data = proposal.data
        # Unit and metric type select the operator. The tool still validates the ordered inputs.
        if (state.get("adaptive") and data and data.operation == "difference"
                and data.unit == "percentage_points" and is_rate(data.metric) and len(scope.targets) == 2):
            proposal = proposal.model_copy(update={
                "data": data.model_copy(update={"operation": "percentage_point_change"}),
            })
        try:
            plan, delegate, research = compile_assignment(
                scope, proposal, request, work.catalog, config, period_selection=state.get("short_dialogue", False),
            )
        except InvalidCalculation as exc:
            if (not state.get("independently_requested") or not proposal.research
                    or proposal.research.subject != "independent"
                    or scope.save_baseline or len(scope.targets) != 1 or scope.amount == scope.explanation):
                raise
            # Preserve the full request in state. Only project the worker contract.
            plan, delegate, research = compile_assignment(
                scope.model_copy(update={"amount": None}), Assignment(research=proposal.research),
                request, work.catalog, config,
            )
            gap["data_gap"] = str(exc)
        if state.get("short_dialogue") and delegate and delegate.research:
            delegate = replace(delegate, research=replace(delegate.research, recover_disclosure=True))
        cutoff = CutoffDecision(prepared.request.as_of, scope.cutoff, scope.cutoff_source)
        request = request.within_documents(plan.report_document_ids)
        if state.get("short_dialogue") and research and not (delegate and delegate.select_peer):
            request = request.with_verified_history(
                (b.pin.document_id, work.catalog.by_id[b.pin.document_id].sha256)
                for b in scope.targets if b.history_turn
            ).with_checked_plan(work.catalog, research, work.executor.legacy.config.pipeline)
        work.prepared = replace(prepared, request=request,
                                cutoff=cutoff, plan=research, supervisor_resolution=None,
                                # A bound plan replaces the legacy context and its reuse decisions.
                                planning_context=None, reuse_checked=True, explanation_only=bool(gap))
        recent = prepared.planning_context.recent_users if prepared.planning_context else ()
        return {"plan": plan, "assignment": proposal, "delegation": delegate,
                "delivery_history": tuple(r.question for r in recent), **gap}

    return _step(work, "assign", scope.model_dump(mode="json"), compile_plan)


def selected_period_proof(proof, year):
    """Project independently cited sentences without rewriting the original trace."""
    from finrag.answering.claims import render_claim

    draft = proof.draft.get("structured_answer", {})
    # Only server-restored, literal source sentences may retain a contextual
    # comparator. The model cannot set this field through the claim schema.
    source_lines = {render_claim(c["text"], c["sources"]) for c in proof.draft.get("claim_bindings", [])
                    if c.get("source_period") == year}
    sections, dropped = [], 0
    for section in draft.get("sections", []):
        kept = []
        text = project_source_quotes(section.get("answer", ""), proof.evidence)
        for sentence in explanation_sentences(text, inline_suffix=True):
            if (_years(sentence) == {year} or sentence in source_lines) and CITATION.search(sentence):
                kept.append(sentence)
            else:
                dropped += 1
        if not kept:
            return None, dropped
        sections.append({**section, "answer": "\n".join(kept)})
    if not sections:
        return None, dropped
    projected = {**proof.draft, "structured_answer": {**draft, "sections": sections}}
    return replace(proof, draft=projected), dropped


def join_independent_disclosure(state: StagedState, work: Work):
    """Keep only cited disclosure claims. Never promote them to a financial result."""
    from finrag.financial.explanation import review_explanation

    work.control.enter_node("financial_join")
    result = state["research"]
    with work.trace.stage("financial_join", {"data_gap": state["data_gap"],
                                             "research_outcome": result.outcome}) as span:
        if result.outcome in (Outcome.ANSWERED, Outcome.PARTIAL) and not result.error_code:
            proof = state["research_proof"]
            handoff = ExplanationHandoff(work.prepared.plan, {"explanation": frozenset(
                state["plan"].report_document_ids)}, {"explanation": ()}, recover_disclosure=True)
            accepted, gaps, _, audit = review_explanation(
                handoff, proof.draft, proof.evidence, allow_comparison=False,
            )
            span["outputs"]["explanation_audit"] = audit
            if text := accepted.get("explanation"):
                if gaps and "claim_bindings" in proof.draft:
                    labels = {"explanation": "、".join(c.ticker for c in handoff.plan.companies)}
                    notes = explanation_gap_notes(gaps, labels, audit, "当前证据不足以完整说明：")
                    text = "\n\n".join([text, *notes])
                result = TurnResult(
                    outcome=Outcome.PARTIAL, reason=state["data_gap"], route=result.route,
                    answer=text + "\n\n数值部分的计算条件未通过校验，未提供计算结果。",
                    report_document_ids=result.report_document_ids, evidence=result.evidence,
                    citation_map=result.citation_map, search_queries=result.search_queries,
                    disclosure_as_of=state["plan"].as_of,
                )
            else:
                result = TurnResult(outcome=Outcome.INSUFFICIENT, reason="unverified_disclosure")
        span["outputs"].update(outcome=result.outcome, financial_amount="invalid_request",
                               filing_explanation=state["research"].outcome)
        span["state_after"] = {"result": span["outputs"]}
    return {"result": result}


def check_returns(state: StagedState, runtime: Runtime[Work]):
    """Recheck the actual selected evidence, independently of the Research worker."""
    if state.get("data_gap"):
        written = write_evidence(state, runtime.context)
        return {**written, **join_independent_disclosure({**state, **written}, runtime.context)}
    if state.get("adaptive"):
        from finrag.financial.short_dialogue import retry_disclosure
        retry = retry_disclosure(state, runtime)
        state = {**state, **retry}
    else:
        retry = {}
    if state.get("peer_status") not in {"verified_peer", "verified_period"}:
        return {**retry, **write_evidence(state, runtime.context)}
    blocked = {}
    work = runtime.context
    direction = state["delegation"].select_peer
    receipt = state["verified_receipt"]
    period = state["peer_status"] == "verified_period"
    if period:
        from finrag.financial.explanation import period_winner
        selected = period_winner(receipt, direction)
    else:
        order = verified_order(receipt)
        selected = getattr(order, direction) if order else None
    docs = {row.get("document_id") for row in state["research_proof"].evidence}
    expected = [selected.document_id] if selected else []
    filing = work.catalog.by_id.get(selected.document_id) if selected else None
    bound = bool(filing and filing.sha256 == selected.document_hash and filing.ticker == selected.ticker)
    packet = state.get("evidence_receipt")
    if packet:
        bound = (bound and docs == set(expected)
                 and (not period or state["explanation"].selected_year == selected.fact_fy))
        if bound:
            written = write_evidence(state, work)
            retry.update(written)
            state = {**state, **written}
    ok = bound and verified_report_sources(
        expected, state["research"], state["research_proof"].evidence, work.catalog, state["plan"].as_of,
    )
    dropped = 0
    if period and ok:
        proof, dropped = selected_period_proof(state["research_proof"], selected.fact_fy)
        ok = state["explanation"].selected_year == selected.fact_fy and proof is not None
        if ok:
            retry = {**retry, "research_proof": proof}
    with work.trace.stage("verify_selection", {"direction": direction, "documents": sorted(map(str, docs))}) as span:
        span["outputs"] = {"expected": sorted(expected), "accepted": ok}
        if period and selected:
            span["outputs"]["expected_fact_year"] = selected.fact_fy
            span["outputs"]["omitted_sentences"] = dropped
    if not ok:
        blocked = {"research": None, "research_proof": None, "explanation": None,
                   "peer_status": "period_unavailable" if period else "unverified_selection", "peer_request": None}
        if packet and bound:
            blocked["peer_status"] = "unverified_explanation"
        else:
            work.trace.data.update(runtime_evidence=[], generation={})
    return {**retry, **blocked}


def record_baseline(state: StagedState, result: TurnResult, runtime: Runtime[Work]):
    scope = state["bound_scope"]
    if scope.save_baseline and result.outcome == Outcome.ANSWERED and not result.error_code:
        source, = scope.targets
        if result.report_document_ids == [source.pin.document_id] and result.resolved_intent:
            if state.get("short_dialogue"):
                result.comparison_document_hash = runtime.context.catalog.by_id[source.pin.document_id].sha256
            result.comparison_definition = ComparisonBasis(
                ticker=source.target.ticker, base_fiscal_year=source.target.year,
                metric=state["assignment"].data.metric, business_scope="consolidated",
                presentation="reported", source_document_id=source.pin.document_id,
                unit=result.resolved_intent.unit,
            )


def strict_plan(state: StagedState, runtime: Runtime[Work]):
    """One planning node with three traced phases. No partial plan crosses the dispatch edge."""
    work = runtime.context
    work.control.enter_node("financial_plan")
    work.trace.operation_id = work.control.operation_id
    update = {}
    phases = (understand, bind, assign)
    if state.get("short_dialogue"):
        from finrag.financial.short_dialogue import bind_with_review, recent_context, supplement
        if work.catalog is None:
            work.control.before_sql()
            work.catalog = work.executor.legacy.store.catalog()
        work.prepared = replace(work.prepared, planning_context=recent_context(work))
        phases = (understand, bind_with_review, supplement, assign)
    for phase in phases:
        update.update(phase({**state, **update}, runtime))
        if "result" in update:
            if (state.get("adaptive") and not update.get("reviewed")
                    and update["result"].outcome == Outcome.INVALID):
                from finrag.financial.short_dialogue import review_boundary

                closed = review_boundary({**state, **update}, work)
                if closed:
                    update.update(result=closed, reviewed=True)
            return update
    return update


@lru_cache(maxsize=1)
def _graph():
    graph = StateGraph(StagedState, context_schema=Work)
    graph.add_node("plan", strict_plan)
    graph.add_edge(START, "plan")
    graph.add_conditional_edges("plan", lambda state: END if "result" in state else "dispatch", [END, "dispatch"])
    return connect_workers(graph, check=check_returns, commit=record_baseline).compile(name="staged_supervisor")


def replay(work: Work, scope_reply: dict, task_reply: dict, *, short_dialogue=False, review_reply=None):
    """Only fixed proposals and offline worker dependencies. Do not commit conversation state."""
    if not work.executor.supervised or work.control.provider_calls_enabled:
        raise ValueError("staged_replay_requires_offline_control")
    if review_reply is not None and not short_dialogue:
        raise ValueError("review_requires_short_dialogue")
    return _graph().invoke({"scope_reply": scope_reply, "task_reply": task_reply,
                            "short_dialogue": short_dialogue, "adaptive": review_reply is not None,
                            "review_reply": review_reply}, context=replace(work))


def strict_opening(work: Work) -> TurnResult:
    """Only the opening changes. Use the same session, budget, provider trace and worker nodes."""
    if not work.executor.supervised or work.turn.sequence != 1 or not work.control.provider_calls_enabled:
        raise ValueError("strict_opening_requires_live_first_turn")
    if not callable(getattr(work.executor.legacy.model, "generate_structured", None)):
        raise TypeError("strict_planner_provider_required")
    work.trace.data["inputs"]["as_of"] = str(work.prepared.request.as_of)
    return _graph().invoke({}, context=work)["result"]


def run_short_dialogue(work: Work, *, adaptive: bool) -> TurnResult:
    """Only for an explicitly selected experiment. Both arms share all worker dependencies."""
    if not work.executor.supervised or not work.control.provider_calls_enabled:
        raise ValueError("supervised_live_experiment_required")
    if not callable(getattr(work.executor.legacy.model, "generate_structured", None)):
        raise TypeError("strict_planner_provider_required")
    work.trace.data["inputs"]["as_of"] = str(work.prepared.request.as_of)
    work.trace.data["supervision"] = "bounded" if adaptive else "single_plan"
    return _graph().invoke({"short_dialogue": True, "adaptive": adaptive}, context=work)["result"]
