"""Bind a research follow-up to a previously cited report, never to prior prose."""

import re

from pydantic import ValidationError

from finrag.agent.conversation_planning import FOLLOWUP_CARRY_FORWARD, validate_conversation_plan
from finrag.agent.planner import CompanyScope, PlanRejected
from finrag.agent.scope import FACT_YEAR, explicit_fiscal_years
from finrag.agent.state import Outcome
from finrag.financial.delivery import SAME_FILING
from finrag.retrieval.search import prepare_searches

COMPARE = re.compile(r"对比|比较|对照|\b(?:compare|comparison|contrast)\b", re.IGNORECASE)
SIDE_BY_SIDE = re.compile(r"并排|并列|\b(?:alongside|side[ -]by[ -]side)\b", re.IGNORECASE)
SWITCH = re.compile(r"换到|换成|再看|转到|另一个|那.{1,20}呢|\b(?:switch to|what about|how about)\b", re.IGNORECASE)
LOCAL_ONLY = re.compile(
    r"上年|去年|同比|环比|自身|自己|同期|前后|两次|不(?:用|要|必)?(?:再)?(?:对比|比较)|只看|仅看"
    r"|\b(?:only (?!compare\b)|itself|last year|prior year|yoy|do not compare)\b", re.IGNORECASE,
)
HISTORY_LIMIT = re.compile(
    r"上轮|上一轮|上次|刚才|作为背景|之前的|前者|此前|\b(?:previous|prior|last) (?:answer|turn|response)\b",
    re.IGNORECASE,
)


def cited_report(prior, as_of, catalog, *, replay_scope=False):
    """Use the citation snapshot as a locator. Fresh search still supplies evidence."""
    if (not prior or prior.outcome != Outcome.ANSWERED or prior.error_code
            or not prior.presentation or prior.presentation.as_of != as_of or prior.disclosure_as_of != as_of):
        return None
    citations = list(prior.presentation.citations.values())
    documents = {citation.document_id for citation in citations}
    if len(documents) != 1 or not documents.issubset(prior.report_document_ids):
        return None
    filing = catalog.by_id.get(next(iter(documents)))
    if (not filing or filing.filed_at > as_of.isoformat()
            or any(c.document_hash != filing.sha256 for c in citations)):
        return None
    editions = {f.id for f in catalog.by_company_year[filing.ticker, filing.fiscal_year]
                if f.filed_at <= as_of.isoformat()}
    # Repeating an unchanged search may include amendments only if they were
    # already in scope. Choosing a particular edition still requires uniqueness.
    if replay_scope:
        return filing if editions == set(prior.report_document_ids) else None
    return filing if len(editions) == 1 else None


def restore_peer_search(resolved, request, context, catalog, turns):
    """Restore only a missing search that the current intent explicitly requests."""
    plan, intent = resolved.research, resolved.intent
    focus, key = context.latest_focus, context.latest_focus_turn_id
    if (not focus or len(focus.tickers) != 1 or not focus.metric or intent.metric != focus.metric
            or intent.business_scope != focus.business_scope or focus.business_members or intent.business_members
            or intent.formula or focus.formula or intent.history_source_turn_ids != [key]
            or not context.recent_users or context.recent_users[-1].turn_id != key
            or context.pending_clarification or context.comparison_status != "inactive"
            or context.required_history_turn_id or context.comparison_origin or request.reading_context
            or any((request.confirmed_context or {}).get(k)
                   for k in ("ticker", "companies", "excluded_tickers", "report_years", "report_document_id"))
            or resolved.retained_result_ids or getattr(resolved, "data", None)
            or plan.action != "retrieve" or plan.excluded_tickers or plan.unavailable_entities
            or len(plan.companies) != 1 or len(plan.tasks) != 1 or len(plan.needs) != 1
            or not (COMPARE.search(request.question) or SIDE_BY_SIDE.search(request.question))
            or LOCAL_ONLY.search(request.question)
            or SAME_FILING.search(request.question) or catalog.explicit_exclusions(request.question, request.as_of)):
        return None
    prior = next((t.result for t in turns if t.id == key and t.can_update_context), None)
    doc = cited_report(prior, request.as_of, catalog, replay_scope=True)
    company, task, need = plan.companies[0], plan.tasks[0], plan.needs[0]
    if (not doc or doc.id not in context.prior_report_ids or prior.resolved_intent != focus
            or focus.tickers != [doc.ticker] or focus.fact_years != [doc.fiscal_year]
            or len(prior.search_queries) != 1 or len(company.report_years) != 1
            or catalog.mentions(prior.search_queries[0]) - {doc.ticker}
            or explicit_fiscal_years(prior.search_queries[0]) - {doc.fiscal_year}
            or company.ticker == doc.ticker or task.tickers != [company.ticker] or task.depends_on
            or set(intent.tickers) != {doc.ticker, company.ticker}
            or set(intent.fact_years) != {doc.fiscal_year, *company.report_years}
            or catalog.mentions(request.question) != {company.ticker}
            or plan.temporal_scope is None or plan.temporal_scope.source != "user_question"
            or need.source_quote != request.question or task.need_ids != [need.id]):
        return None
    peer = CompanyScope(ticker=doc.ticker, source_mention=doc.ticker, report_years=[doc.fiscal_year])
    lookup = task.model_copy(update={
        "id": "peer" if task.id != "peer" else "prior", "tickers": [doc.ticker],
        "dense_queries": prior.search_queries, "keywords": [focus.metric.replace("_", " ")],
    })
    updated = plan.model_copy(update={"companies": [company, peer], "tasks": [task, lookup]})
    return resolved.model_copy(update={"research": updated}), need.id


def shared_comparison(question, needs):
    """A planner may quote an entire comparison or split its coordinated objects."""
    if any(all(n.source_quote in anchor.source_quote for n in needs) for anchor in needs):
        return True
    # Only extend the quoted comparison through an explicit conjunction.
    # An independent sentence, new instruction, or repeated anchor is ambiguous.
    if any(question.count(n.source_quote) != 1 for n in needs):
        return False
    spans = sorted((question.index(n.source_quote), len(n.source_quote)) for n in needs)
    start, length = spans[0]
    end = start + length
    if not COMPARE.search(question[start:end]):
        return False
    for pos, size in spans[1:]:
        if pos > end and not re.fullmatch(r"\s*(?:和|与|及|以及|、|and|&)\s*", question[end:pos], re.IGNORECASE):
            return False
        if re.match(r"(?:再|另外|另查|还要|请|also\b|then\b)", question[pos:], re.IGNORECASE):
            return False
        end = max(end, pos + size)
    return True


def named_peer_year(question, catalog, cutoff, companies, filing):
    """An FY in the new issuer's clause cannot silently re-date a cited peer."""
    if (len(companies) != 2 or not COMPARE.search(question) or LOCAL_ONLY.search(question)
            or re.search(r"同年|同一财年|统一|均按|都用|都按|两家都|same (?:fiscal )?year|both in", question, re.IGNORECASE)):
        return None
    other = next((c for c in companies if c.ticker != filing.ticker), None)
    if (not other or len(other.report_years) != 1 or filing.fiscal_year in other.report_years
            or any(c.report_years != other.report_years for c in companies)):
        return None
    has_old = has_new = False
    for clause in re.split(r"[,，。！？!?；;]", question):
        names = catalog.mentions(catalog.issuer_text(clause, cutoff))
        dates = list(FACT_YEAR.finditer(clause))
        if dates:
            if (names != {other.ticker} or len(dates) != 1
                    or explicit_fiscal_years(clause) != set(other.report_years)):
                return None
            has_new = True
        if re.search(r"20\d\d", FACT_YEAR.sub("", clause)):
            return None
        if names == {filing.ticker} and HISTORY_LIMIT.search(clause) and not re.search(r"背景|忽略|不要|排除", clause):
            has_old = True
    return other.report_years[0] if has_old and has_new else None


def bind_research_scope(resolved, request, context, turns, catalog, config):
    """Repair two opposite mistakes only when a single cited referent is provable."""
    plan, intent = resolved.research, resolved.intent
    focus, key = context.latest_focus, context.latest_focus_turn_id
    question = request.question
    if (
        not focus or intent.history_source_turn_ids != [key] or context.comparison_status != "inactive"
        or context.pending_clarification or context.explicit_comparison_patch or context.required_history_turn_id
        or context.comparison_origin or resolved.retained_result_ids or getattr(resolved, "data", None)
        or plan.action != "retrieve" or plan.period_basis != "report_fy" or plan.unavailable_entities
        or plan.excluded_tickers or not plan.temporal_scope or plan.temporal_scope.source == "catalog_default"
        or not plan.tasks or any(t.depends_on for t in plan.tasks) or request.reading_context
        or any((request.confirmed_context or {}).get(k) for k in ("ticker", "companies", "report_document_id", "report_years"))
    ):
        return resolved, {}
    previous = next((t for t in context.recent_users if t.turn_id == key), None)
    prior = next((t.result for t in turns if t.id == key), None)
    filing = cited_report(prior, request.as_of, catalog)
    if not previous or not filing or filing.id not in context.prior_report_ids:
        return resolved, {}
    ticker, year = filing.ticker, filing.fiscal_year
    if ticker not in focus.tickers or focus.fact_years != [year] or ticker in plan.excluded_tickers:
        return resolved, {}
    current = [n for n in plan.needs if n.source_quote in question]
    if not current:
        return resolved, {}
    # Select live work by its need IDs, independent of how many tasks the
    # planner used for history. Never merge distinct searches or dependencies.
    current_ids = {n.id for n in current}
    active = [t for t in plan.tasks if current_ids.intersection(t.need_ids)]
    named = catalog.mentions(catalog.issuer_text(question, request.as_of))
    prior_scope = CompanyScope(ticker=ticker, report_years=[year], source_mention=ticker)
    copied_year = named_peer_year(question, catalog, request.as_of, plan.companies, filing)
    tasks = None
    limitations = [text for text in plan.limitations if not HISTORY_LIMIT.search(text)]
    if (copied_year and focus.tickers == [ticker] and ticker in named
            and named == set(intent.tickers) == {c.ticker for c in plan.companies}
            and len(current) == len(plan.needs) and intent.fact_years == [copied_year]
            and all(not any(FACT_YEAR.search(q) or re.search(r"20\d\d", q) for q in (*t.dense_queries, *t.keywords))
                    for t in plan.tasks if ticker in t.tickers)):
        mode = "restore_comparison_report"
        companies = [prior_scope if c.ticker == ticker else c for c in plan.companies]
        tasks = plan.tasks
        peer_needs = {nid for t in tasks if ticker in t.tickers for nid in t.need_ids}
        delivery = [n.model_copy(update={"description": n.source_quote}) if n.id in peer_needs
                    and FACT_YEAR.search(n.description) else n for n in current]
        limitations = [s for s in plan.limitations if not (
            ticker in catalog.mentions(s) and FACT_YEAR.search(s) and s not in question
        )]
    elif len(active) != 1 or not current_ids.issubset(active[0].need_ids):
        return resolved, {}
    elif (
        SWITCH.search(question) and COMPARE.search(question) and not LOCAL_ONLY.search(question)
        and re.search(r"也|同样|上(?:次|轮)|刚才|前者|\b(?:also|too|previous|earlier|likewise)\b", question, re.IGNORECASE)
        and focus.tickers == [ticker] and ticker not in named and len(named) == 1
        and named == set(intent.tickers) and len(plan.companies) == 1 and len(plan.tasks) == 1
        and len(current) == len(plan.needs)
        and shared_comparison(question, current)
        and len(plan.companies[0].report_years) == 1 and intent.fact_years == plan.companies[0].report_years
        and not SAME_FILING.search(question)
    ):
        # Preserve the two actual report years. Avoid a cross product of years and companies.
        mode = "restore_comparison_report"
        companies = [*plan.companies, prior_scope]
        detail = f" 对照上轮 {ticker} FY{year}，按本轮指定维度分别核实，不复述其他指标。"
        task = active[0]
        neutral = [q for q in task.dense_queries if not catalog.mentions(q) and not explicit_fiscal_years(q)]
        if not neutral:
            return resolved, {}
        task = task.model_copy(update={"tickers": [c.ticker for c in companies], "dense_queries": neutral})
        delivery = [n.model_copy(update={"description": n.description + detail}) for n in current]
    elif (
        SAME_FILING.search(question) and not named and not FOLLOWUP_CARRY_FORWARD.search(question)
        and not re.search(r"另一|两家|双方|前者|后者|上一份|\b(?:other|previous|former|latter)\b", question, re.IGNORECASE)
        and len(focus.tickers) > 1 and set(intent.tickers) == set(focus.tickers)
        and prior.route == "financial_tools" and focus.formula == "difference"
        and len(current) == 1 and len(plan.needs) > 1 and intent.fact_years == [year]
        and all(c.report_years == [year] for c in plan.companies)
        and all(n.source_quote and n.source_quote in previous.question for n in plan.needs if n.id not in current_ids)
        and not catalog.mentions(current[0].description) - {ticker}
        and not catalog.business_mentions(question, request.as_of)
    ):
        # A conditional explanation was delivered for just one of the peers.
        # Re-query that report for the current objective, never re-run the ranking.
        mode = "follow_cited_explanation"
        delivery = current
        need = current[0]
        companies = [prior_scope]
        task = active[0].model_copy(update={
            "tickers": [ticker], "need_ids": [need.id],
            "dense_queries": [need.description], "keywords": [need.source_quote],
        })
    else:
        return resolved, {}
    if tasks is None:
        tasks = [task]
    selected = [c.ticker for c in companies]
    years = list(dict.fromkeys(y for c in companies for y in c.report_years))
    scope = " / ".join(f"{c.ticker} FY{c.report_years[0]}" for c in companies)
    updated = plan.model_copy(update={
        "companies": companies, "needs": delivery, "tasks": tasks, "limitations": limitations,
        "period_interpretation": scope,
        "temporal_scope": plan.temporal_scope.model_copy(update={
            "analysis_period": scope, "rationale": f"本轮问题与上轮引用的 {ticker} FY{year} 年报共同确定范围。",
        }),
    })
    refreshed = intent.model_copy(update={
        "question": f"{scope} · {question}", "tickers": selected, "fact_years": years,
        **({"metric": None, "unit": None, "formula": None} if mode == "follow_cited_explanation" else {}),
    })
    try:
        candidate = type(resolved).model_validate({
            **resolved.model_dump(), "research": updated.model_dump(), "intent": refreshed.model_dump(),
        })
        validate_conversation_plan(candidate, request, context, catalog, config)
        prepare_searches(candidate.research, catalog, config)
    except (ValidationError, PlanRejected):
        return resolved, {}
    return candidate, {
        "research_scope": mode, "history_turn": key, "cited_report": filing.id,
        "previous_companies": intent.tickers, "selected_companies": selected,
        "selected_reports": {c.ticker: c.report_years for c in companies},
        "original_plan_limitations": plan.limitations,
        "history_support_only_need_ids": [n.id for n in plan.needs if n.id not in current_ids],
        "delivery_need_ids": [n.id for n in delivery],
    }
