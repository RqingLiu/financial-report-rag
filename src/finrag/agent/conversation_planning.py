"""One-call conversational intent and retrieval planning with separate scope authority."""

import json
import re
from typing import Literal

from pydantic import Field, model_serializer

from finrag.agent.comparison_memory import (
    has_restatement_candidate,
    requested_comparison,
    validated_definition,
)
from finrag.agent.planner import (
    PLANNER_PROMPT,
    CompanyScope,
    Contract,
    Plan,
    PlanRejected,
    TemporalScope,
    _plan_with_contract,
    validate_plan,
)
from finrag.agent.scope import explicit_fiscal_years
from finrag.agent.state import (
    Outcome,
    PendingClarification,
    ResolvedIntent,
    SavedComparison,
    apply_comparison_patch,
)

VERSION = "conversation-plan-v5-scope"
FOCUSED_VERSION = "conversation-plan-v6-current-request"
FOCUS_GUIDANCE = """
优先核对本轮原话到底要求交付什么。need 只对应本轮要求的交付项，包括原话明确要求沿用、对照或重算的结果。
近期任务仅用于解释指代和范围。已经回答的内容只在当前结论依赖它时取证，不主动重复前轮问题。
找表、获取比较基数及核对定义属于取证前提，放进服务于当前 need 的 task，不另写成面向用户的 need。
单问金额、变化方向、能否判断时，不扩展为背景、原因或其他指标。答复所需的原文口径、边界和必需子问题仍要保留。
明确的多对象对照保留所有请求对象。分清用户指代的业务、客户或产品与要检索的报告主体。
各 need 用最小且足以覆盖原问的目标描述，按用户最想知道的结论排序。
"""
# Anchor vocabulary describes references to an agreement. A generic comparison or a
# prior-period query alone does not activate a saved baseline.
PAST = r"(?:早先|先前|之前|此前|前面|一开始|刚才|原先|事先|原来|已确认|约定|定过|saved|agreed|prior|earlier|original|previously)"
BASIS = r"(?:基准|基线|参照|标尺|baseline|benchmark|yardstick)"
COMPARISON_REFERENCE = re.compile(
    rf"{PAST}[^。！？.!?\n]{{0,24}}{BASIS}|{BASIS}[^。！？.!?\n]{{0,24}}(?:we set|we agreed|from earlier)",
    re.IGNORECASE,
)

NEGATED_REFERENCE = re.compile(
    r"(?:不要|别|不用|不再|忽略)\s*(?:再?用|按|参考)?\s*$"
    r"|(?:do not use|don't use|ignore|discard)\s+(?:the\s+)?$",
    re.IGNORECASE,
)
FORMAT_ONLY = re.compile(
    r"(?:别|不要|不必|无需)加(?:新|任何)|只(?:需|要|做)?(?:改|换|调整)格式|"
    r"\b(?:no new (?:facts|data|information)|format(?:ting)? only|without adding anything)\b",
    re.IGNORECASE,
)
FORMAT_FOLLOWUP = re.compile(
    r"(?:整理|改成|换成|排成)[^。！？?]{0,16}(?:表|列表)|\b(?:format|reformat|put|turn)\b[^?]{0,40}\b(?:table|list)\b",
    re.IGNORECASE,
)

CONVERSATION_PROMPT = (
    PLANNER_PROMPT
    + """
当前是多轮会话。顶层只返回 intent、retained_result_ids、research 三个字段。上面的计划格式放进 research。
intent 输出独立问题 question、当前意图覆盖的 tickers、事实财年 fact_years，以及可确定的 metric、business_scope、formula、unit。
当前原话、用户本轮背景和已确认约束优先。recent_users 仅用于解析当轮引用，不是必须继续查询的公司或财年。
普通省略只从 latest_focus 继承本轮没有变更的字段。先辨别本轮是否切换了业务范围或指标，再解释省略。latest_focus 是先前解释，不是财务证据或确认。
公司合并报表或公司整体总额的要求覆盖前面的分部范围。只有原话明确把合并限定在若干业务以内，才查分部合计。
只改单位或展示时，保持上一轮对象、财年、指标、业务范围和计算口径。intent、needs 和 tasks 对业务范围必须一致。
“利润、盈利、赚多少”对应利润指标。收入是不同指标，不能作为利润基准。无法辨别经营利润、净利润等且会改变结果时，只确认利润口径。
pending_clarification 是本次明确关联的追问。用户回答缺项时继续此前任务；用户提出新问题时当前原话优先。
需要从 recent_users 或 latest_focus 继承时，在 intent.history_source_turn_ids 列相应回合 ID，勿引用未使用的回合。
comparison_status=available 时继承该已确认比较。在 intent.comparison_source_turn_id 填确认回合 ID，
metric 和 business_scope 原样填写已确认值；fact_years 包含基准期。如果旧定义或旧资料不能使用，明确说明。
comparison_status=missing 表示旧比较定义需要补充，输出 clarify，问最少的缺项；不要从目录挑一个可能的分部或基准期。
公司、期间及焦点有合法依据时，先检索可独立回答的事实或边界。仅在歧义会改变答案时追问缺项。
上一轮已给出同范围收入和经营利润时，可以明确按经营利润率解释“利润率”。归因缺完整数字时仍可核查披露的驱动因素。
纯格式且禁止新增事实的追问只使用经授权的旧结果，缺少行级结果时不得新增检索事实充当旧回答。
明确指定保存比较基准时，保留用户要求的指标和业务范围。涉及重述时选含该事实财年重述列的后续报告或修订报告。
目录不能决定用户要表达的口径。财报所属财年和事实财年分别填写，不自行改动输入 as_of。
事实财年的独立报告缺失时，仍可查符合用户约束和披露截止日的报告比较列；只有用户明确限定原报告或无法安全取证时才因报表来源追问。
追问归因或可推断范围时，原问的归因判断是本轮任务，先前的金额计算只是背景。优先交付证据允许的判断，再说明无法分解的部分。
intent.tickers 同时覆盖保留展示和新查的公司；research.companies/tasks 只放本轮需要新检索的公司。
retained_result_ids 只可选 eligible_results 中经应用许可、与本轮意图相符的标识。要求加一项时可以保留已核验旧结果，
但保留不代表需要重查，也不能把旧结果当成新事实或计算输入。没有可用句柄就不声称已保留。
公司 source_mention 是支持该 ticker 的公司别名，不能填写财年、产品描述或比较数字。省略公司时优先引用 latest_focus 的 ticker 及其 turn ID。
temporal_scope.source=user_question 仅指当轮原话。逐字引用已选择的历史时使用 reading_context 并填写 history_source_turn_ids。
confirmed_context 仅指显式确认对象。澄清中如不能绑定分析期，使用 source=clarification 和空引用。
旧问题里的公司、年和排除词只用于本轮实际继承的对应字段。
"""
)


class PriorUserTurn(Contract):
    turn_id: str = Field(min_length=1, max_length=64)
    question: str = Field(min_length=1, max_length=16000)


class RetainedResult(Contract):
    """Presentation handle issued by a caller after validating the source-backed result."""

    result_id: str = Field(min_length=1, max_length=128)
    source_document_id: str = Field(min_length=1, max_length=128)
    ticker: str = Field(min_length=1, max_length=32)
    metric: str = Field(min_length=1, max_length=200)
    business_scope: str = Field(min_length=1, max_length=200)
    fact_year: int = Field(ge=1900, le=9999)


class ConversationPlanningContext(Contract):
    recent_users: list[PriorUserTurn] = Field(default_factory=list, max_length=2)
    latest_focus: ResolvedIntent | None = None
    latest_focus_turn_id: str | None = None
    prior_report_ids: list[str] = Field(default_factory=list, max_length=256)
    cutoff_locked: bool = False
    explicit_comparison_patch: bool = False
    pending_clarification: PendingClarification | None = None
    comparison_status: Literal["inactive", "available", "missing"] = "inactive"
    comparison: SavedComparison | None = None
    eligible_results: list[RetainedResult] = Field(default_factory=list, max_length=12)
    archived_user: PriorUserTurn | None = None
    required_history_turn_id: str | None = None
    history_ticker: str | None = None
    comparison_origin: PriorUserTurn | None = None
    comparison_fact_years: list[int] | None = None

    @model_serializer(mode="wrap")
    def omit_inactive_history(self, serialize):
        return {k: v for k, v in serialize(self).items() if v is not None or k not in {
            "archived_user", "required_history_turn_id", "history_ticker",
            "comparison_origin", "comparison_fact_years",
        }}


class ConversationPlan(Contract):
    intent: ResolvedIntent
    retained_result_ids: list[str] = Field(max_length=12)
    research: Plan


def observed_report_ids(trace):
    metadata = trace.get("metadata_response") or {}
    if report_ids := metadata.get("report_document_ids"):
        return list(dict.fromkeys(report_ids))[:256]
    if document_id := metadata.get("document_id"):
        return [document_id]
    return list(
        dict.fromkeys(
            doc for search in trace.get("search_records", []) for doc in search.get("documents", [])
        )
    )[:256]


def build_planning_context(conversation, turn, history, *, eligible_results=()):
    """Project committed prior turns. Never copy assistant prose into scope provenance."""
    if turn.conversation_id != conversation.id:
        raise ValueError("planning_turn_conversation_mismatch")
    topic_switch = turn.input.interaction == "topic_switch"
    recent = []
    if not topic_switch:
        for previous in sorted(history, key=lambda record: record.sequence, reverse=True):
            if (
                previous.conversation_id != turn.conversation_id
                or previous.sequence >= turn.sequence
                or previous.status != "completed"
            ):
                continue
            recent.append(previous)
            if len(recent) == 2 or previous.input.interaction == "topic_switch":
                break
    # A reformatted answer copies an earlier intent and may cite only a subset of
    # its reports. Keep the user turn visible without treating either as new research.
    research_turns = [
        record for record in recent
        if record.result and not (
            record.result.route == "transform" and record.result.presentation is not None
        )
    ]
    latest_focus = next(
        (
            record
            for record in research_turns
            if record.result.outcome in {Outcome.ANSWERED, Outcome.PARTIAL}
            and record.result.resolved_intent is not None
            and record.result.answer.strip()
            and not record.result.error_code
        ),
        None,
    )
    latest_reports = next(
        (
            item.result.report_document_ids
            for item in research_turns
            if not item.result.error_code and item.result.report_document_ids
        ),
        [],
    )
    comparison = None
    status = "inactive"
    question = turn.input.raw_message
    references_saved = any(
        not NEGATED_REFERENCE.search(question[: match.start()])
        for match in COMPARISON_REFERENCE.finditer(question)
    )
    if not topic_switch and references_saved and not requested_comparison(question):
        comparison = apply_comparison_patch(
            conversation.comparison_baseline, turn.input.comparison_patch, turn.id
        )
        status = "available" if comparison else "missing"
    return ConversationPlanningContext(
        recent_users=[
            PriorUserTurn(turn_id=record.id, question=record.input.raw_message)
            for record in reversed(recent)
        ],
        latest_focus=latest_focus.result.resolved_intent if latest_focus else None,
        latest_focus_turn_id=latest_focus.id if latest_focus else None,
        prior_report_ids=latest_reports,
        cutoff_locked=turn.input.scope_patch.set.as_of is not None,
        explicit_comparison_patch=turn.input.comparison_patch is not None,
        pending_clarification=(
            conversation.pending
            if not topic_switch
            and conversation.pending
            and turn.input.clarification_id == conversation.pending.id
            and conversation.pending.scope_revision == turn.input.expected_revision
            else None
        ),
        comparison_status=status,
        comparison=comparison,
        eligible_results=[] if topic_switch else list(eligible_results),
    )


def history_sources(context):
    sources = {turn.turn_id: [turn.question] for turn in context.recent_users}
    if context.archived_user:
        sources[context.archived_user.turn_id] = [context.archived_user.question]
    if context.comparison_origin:
        sources[context.comparison_origin.turn_id] = [context.comparison_origin.question]
    if context.latest_focus is not None and context.latest_focus_turn_id in sources:
        sources[context.latest_focus_turn_id].append(context.latest_focus.model_dump_json())
    return sources


def reconcile_provenance(result, request, context, catalog):
    """Repair provenance labels using traceable server inputs, never invented text."""
    research, intent = result.research, result.intent
    sources = history_sources(context)
    selected_ids = list(dict.fromkeys(intent.history_source_turn_ids))
    selected = {company.ticker for company in research.companies}
    current_text = request.question + "\n" + request.reading_context
    focus = context.latest_focus
    focus_id = context.latest_focus_turn_id
    confirmed = request.confirmed_context or {}
    # A single authorized recent issuer can explain omission without a second model call.
    if (
        research.action == "retrieve"
        and len(research.companies) == 1
        and selected_ids
        and set(selected_ids) <= sources.keys()
        and focus
        and focus_id in sources
        and len(focus.tickers) == 1
        and selected == set(focus.tickers) == set(intent.tickers)
        and not catalog.mentions(current_text)
        and not catalog.business_mentions(current_text, request.as_of)
        and not any(confirmed.get(k) for k in ("ticker", "companies", "report_document_id"))
        and not selected.intersection(confirmed.get("excluded_tickers", []))
    ):
        company = research.companies[0]
        mention = company.source_mention
        is_bound = catalog.mentions(mention) == selected or any(
            catalog.business_mentions(text, request.as_of).get(mention) == company.ticker
            for tid in set(selected_ids) | {focus_id}
            for text in sources[tid]
        )
        if not is_bound or not any(
            mention in text for tid in selected_ids for text in sources[tid]
        ):
            if focus_id not in selected_ids:
                selected_ids.append(focus_id)
            if not is_bound or not any(mention in text for text in sources[focus_id]):
                company = company.model_copy(update={"source_mention": company.ticker})
            research = research.model_copy(update={"companies": [company]})
            intent = intent.model_copy(update={"history_source_turn_ids": selected_ids})
    scope = research.temporal_scope
    if scope is not None and scope.source in {
        "user_question",
        "confirmed_context",
        "reading_context",
    }:
        source_text = {
            "user_question": request.question,
            "confirmed_context": json.dumps(request.confirmed_context or {}, ensure_ascii=False),
            "reading_context": request.reading_context,
        }[scope.source]
        quote = scope.source_quote
        inherited = [text for tid in selected_ids for text in sources.get(tid, [])]
        if quote.strip() and quote not in source_text and any(quote in text for text in inherited):
            research = research.model_copy(
                update={"temporal_scope": scope.model_copy(update={"source": "reading_context"})}
            )
    return result.model_copy(update={"research": research, "intent": intent})


def clarification_plan(request, questions, reason):
    return ConversationPlan(
        intent=ResolvedIntent(question=request.question[:1600], tickers=[]),
        retained_result_ids=[],
        research=Plan(
            action="clarify",
            as_of=request.as_of,
            companies=[],
            period_basis="mixed",
            needs=[],
            tasks=[],
            clarification_questions=questions,
            period_interpretation=reason,
            temporal_scope=TemporalScope(
                analysis_period="Pending clarification", source="clarification", rationale=reason
            ),
        ),
    )


def early_conversation_decision(request, context, cutoff, catalog):
    """Return a known clarification or an eligibility result from catalog metadata."""
    from finrag.agent.conversation_cutoff import is_filing_eligibility

    if cutoff and cutoff.needs_clarification:
        return clarification_plan(
            request,
            ["请确认信息披露的截止日期（年月日）。"],
            cutoff.reason,
        ), None
    if context.comparison_status == "missing":
        return clarification_plan(
            request,
            ["请确认要合并比较的业务或指标，以及先前基准的财年和口径。"],
            "missing_saved_comparison",
        ), None
    if not is_filing_eligibility(request.question):
        return None, None
    scope = request.confirmed_context or {}
    explicit = scope.get("report_document_id")
    ids = [explicit] if explicit else context.prior_report_ids
    excluded = set(scope.get("excluded_tickers", []))
    admitted = {item["ticker"]: item["report_years"] for item in scope.get("companies") or []}
    if scope.get("ticker"):
        admitted.setdefault(scope["ticker"], scope.get("report_years"))
    filings = []
    for doc_id in dict.fromkeys(ids):
        filing = catalog.by_id.get(doc_id)
        if not filing or filing.ticker in excluded or (admitted and filing.ticker not in admitted):
            continue
        years = admitted.get(filing.ticker) if admitted else scope.get("report_years")
        if years and filing.fiscal_year not in years:
            continue
        filings.append(filing)
    if len(filings) != 1:
        return clarification_plan(
            request,
            ["请确认要核对哪一份报告（公司和报告财年）。"],
            "filing_identity_not_unique",
        ), None
    filing = filings[0]
    filed = str(filing.filed_at)
    eligible = filed <= request.as_of.isoformat()
    verdict = "可以使用" if eligible else "截至该日尚未公开，不能使用"
    return None, {
        "answer": (
            f"{filing.ticker} FY{filing.fiscal_year} {filing.form} 于 {filed} 披露。"
            f"以 {request.as_of.isoformat()} 为信息截止日，{verdict}。"
            f" [SEC 披露记录]({filing.source_url})"
        ),
        "as_of": request.as_of.isoformat(),
        "eligible": eligible,
        "document_id": filing.id,
        "filed_at": filed,
        "source_url": filing.source_url,
        "source": "filing_metadata",
    }


def plan_conversation_request(
    request, context, catalog, config, llm, cache_dir, *, focus=False, group_scope=False, skill=None,
):
    if group_scope and not context.required_history_turn_id:
        from finrag.agent.group_scope import propose_group_plan

        if binding := propose_group_plan(request, context, catalog):
            plan = ConversationPlan(intent=binding.intent, research=binding.plan, retained_result_ids=[])
            try:
                validate_conversation_plan(plan, request, context, catalog, config)
            except PlanRejected:
                # Typed cutoff and explicit scope remain authoritative.
                pass
            else:
                return plan, {
                    "source": "named_business_group", "model_called": False,
                    "group_members": list(binding.parts), "operation": binding.operation,
                }
    from finrag.agent.segment_followup import propose_segment_margin

    if not context.required_history_turn_id and (margin := propose_segment_margin(request, context, catalog)):
        intent, research, name = margin
        plan = ConversationPlan(intent=intent, research=research, retained_result_ids=[])
        try:
            validate_conversation_plan(plan, request, context, catalog, config)
        except PlanRejected:
            pass
        else:
            return plan, {
                "source": "segment_margin_followup", "model_called": False,
                "business_reference": name,
            }
    version = FOCUSED_VERSION if focus else VERSION
    prompt = CONVERSATION_PROMPT + FOCUS_GUIDANCE if focus else CONVERSATION_PROMPT
    if skill is not None:
        version += f"-{skill.version}"
        prompt += skill.instructions
    if context.required_history_turn_id:
        version += "-verified-history-v1"
        prompt += (
            "\n当轮明确回指原定义。只能按 required_history_turn_id 对应的原话解释回指，"
            "从 archived_user 或近期原话取得限定词，沿用该定义并在 history_source_turn_ids 标注回合 ID。"
            "保留本轮公司、期间及截止日。旧原话只解释意图，金额仍从合规财报取证。"
            "若原话不能确定口径则澄清。"
        )
    if context.comparison_origin:
        version += "-baseline-selection-v1"
        prompt += (
            "\n本轮确认了挂起的比较基准。comparison_origin 是待完成的原始问题。"
            "按原始问题的交付项与财年继续，并采用已确认比较条目。"
            "从原始问题继承财年时，要在 history_source_turn_ids 引用其回合。"
        )
    context = context.model_copy(
        update={"comparison": None} if context.comparison_status != "available" else {}
    )

    first_clarification = None

    def check(result):
        nonlocal first_clarification
        resolved = reconcile_provenance(result, request, context, catalog)
        if (
            resolved.research.action == "retrieve"
            and FORMAT_ONLY.search(request.question)
            and FORMAT_FOLLOWUP.search(request.question)
            and not context.eligible_results
        ):
            return clarification_plan(
                request,
                ["请确认要沿用的条目，或贴出上一轮需要整理的内容。"],
                "format_only_without_verified_prior_rows",
            )
        try:
            validate_conversation_plan(resolved, request, context, catalog, config)
            validated_definition(resolved, request, context, catalog)
        except PlanRejected as exc:
            # A clarification needs no executable scope. Preserve its questions only when
            # a peripheral temporal annotation failed; do not recover an unsafe plan.
            if (
                str(exc)
                not in {
                    "temporal_scope_quote_not_in_source",
                    "inferred_temporal_scope_has_user_quote",
                    "missing_temporal_scope",
                }
                or resolved.research.action != "clarify"
                or resolved.research.tasks
                or resolved.retained_result_ids
            ):
                raise
            questions = resolved.research.clarification_questions
            if not questions or any(not q.strip() or len(q) > 700 for q in questions):
                raise
            return clarification_plan(request, questions[:4], "Clarify before any retrieval")

        if first_clarification is None and can_reconsider_clarification(resolved, request, context):
            first_clarification = resolved
            raise PlanRejected("consider_independently_answerable_followup")
        if first_clarification is not None and resolved.research.action == "retrieve":
            previous = first_clarification.intent
            if (
                resolved.intent.tickers != previous.tickers
                or resolved.intent.business_scope != previous.business_scope
                or not resolved.intent.fact_years
                or not set(resolved.intent.fact_years) <= set(previous.fact_years)
            ):
                raise PlanRejected("clarification_review_changed_scope")
        return resolved

    try:
        result, event = _plan_with_contract(
            request,
            catalog,
            config,
            llm,
            cache_dir,
            response_type=ConversationPlan if skill is None else skill.response_type,
            check=check,
            version=version,
            prompt=prompt,
            conversation=context.model_dump(
                mode="json",
                exclude={"prior_report_ids": True, "cutoff_locked": True,
                         "explicit_comparison_patch": True, "comparison": {"source_pin"}},
            ),
            repair_guidance=(
                "核对历史来源和公司别名。可独立取证时保持已知公司、财年及范围，"
                "只查能回答的部分，并列出待确认的缺项。核心歧义仍在时保留必要追问。"
                "设定基准时，问利润或赚多少就不要选收入；确认利润定义与报告重述列。若原报告缺失但未限制报告版本，先检查可用的事实年度比较列。"
            ),
            should_cache=lambda plan: (
                first_clarification is None or plan.research.action != "clarify"
            ),
            purpose="query_planning" if skill is None else skill.purpose,
            allow_repair=skill is None,
        )
    except PlanRejected as exc:
        if first_clarification is None:
            if not context.required_history_turn_id or str(exc) != "required_history_reference_lost":
                raise
            result = clarification_plan(
                request, ["请确认要沿用的旧口径。"], "required_history_reference_lost",
            )
            event = {"prompt_version": version, "reason": str(exc)}
        else:
            result, event = (
                first_clarification,
                {
                    "prompt_version": version,
                    "clarification_review": "preserved_first_valid_clarification",
                    "reason": str(exc),
                },
            )
    if first_clarification is not None and "clarification_review" not in event:
        event["clarification_review"] = result.research.action
    if definition := validated_definition(result, request, context, catalog):
        event["comparison_definition"] = definition.model_dump(mode="json")
    return result, event


def can_reconsider_clarification(result, request, context):
    focus, intent = context.latest_focus, result.intent
    return bool(
        result.research.action == "clarify"
        and context.comparison_status == "inactive"
        and focus
        and focus.business_scope
        and intent.business_scope == focus.business_scope
        and len(focus.tickers) == 1
        and intent.tickers == focus.tickers
        and intent.history_source_turn_ids
        and set(intent.history_source_turn_ids) <= history_sources(context).keys()
        and set(intent.fact_years).intersection(focus.fact_years)
        and result.research.clarification_questions
        and not FORMAT_ONLY.search(request.question)
        and not FORMAT_FOLLOWUP.search(request.question)
    )


def validate_conversation_plan(result, request, context, catalog, config):
    research = result.research
    intent = result.intent
    if research.as_of != request.as_of:
        raise PlanRejected("conversation_cutoff_changed")
    if context.comparison_status == "missing" and research.action != "clarify":
        raise PlanRejected("saved_comparison_requires_clarification")

    sources = history_sources(context)
    if set(intent.history_source_turn_ids) - sources.keys():
        raise PlanRejected("invalid_history_source")
    provenance = [quote for turn_id in intent.history_source_turn_ids for quote in sources[turn_id]]
    prior = context.comparison
    if intent.comparison_source_turn_id:
        if (
            context.comparison_status != "available"
            or prior is None
            or intent.comparison_source_turn_id != prior.confirmed_in_turn_id
        ):
            raise PlanRejected("invalid_comparison_source")
        provenance.append(prior.basis.model_dump_json())
    elif context.comparison_status == "available" and research.action == "retrieve":
        raise PlanRejected("saved_comparison_reference_lost")

    available = {item.result_id: item for item in context.eligible_results}
    retained = set(result.retained_result_ids)
    if len(available) != len(context.eligible_results) or len(retained) != len(
        result.retained_result_ids
    ):
        raise PlanRejected("duplicate_retained_result")
    if retained - available.keys() or (retained and research.action != "retrieve"):
        raise PlanRejected("unavailable_retained_result")
    retained_scopes = []
    confirmed_document = (request.confirmed_context or {}).get("report_document_id")
    current_years = explicit_fiscal_years(request.question)
    for result_id in result.retained_result_ids:
        item = available[result_id]
        source = catalog.by_id.get(item.source_document_id)
        if (
            source is None
            or source.ticker != item.ticker
            or source.filed_at > str(request.as_of)
            or (confirmed_document and source.id != confirmed_document)
            or item.fact_year not in intent.fact_years
        ):
            raise PlanRejected("retained_result_out_of_scope")
        retained_scopes.append(
            CompanyScope(
                ticker=item.ticker, source_mention=item.ticker, report_years=[source.fiscal_year]
            )
        )
        provenance.append(item.ticker)

    selected = {company.ticker for company in [*research.companies, *retained_scopes]}
    if len(set(intent.tickers)) != len(intent.tickers):
        raise PlanRejected("duplicate_intent_company")
    if research.action == "retrieve":
        if context.required_history_turn_id and (
            context.required_history_turn_id not in intent.history_source_turn_ids
            or context.history_ticker not in selected
        ):
            raise PlanRejected("required_history_reference_lost")
        if context.comparison_origin and (
            context.comparison_origin.turn_id not in intent.history_source_turn_ids
            or not set(context.comparison_fact_years or []) <= set(intent.fact_years)
        ):
            raise PlanRejected("baseline_clarification_intent_lost")
        if selected != set(intent.tickers):
            raise PlanRejected("intent_company_not_covered")
        if not current_years <= set(intent.fact_years):
            raise PlanRejected("explicit_fact_year_lost")
        if intent.comparison_source_turn_id:
            basis = prior.basis
            if (
                basis.base_fiscal_year not in intent.fact_years
                or basis.ticker not in selected
                or basis.metric != intent.metric
                or basis.business_scope != intent.business_scope
            ):
                raise PlanRejected("saved_comparison_scope_lost")
            if basis.presentation == "restated" and not has_restatement_candidate(
                catalog, research.companies, basis.ticker, basis.base_fiscal_year, request.as_of
            ):
                raise PlanRejected("saved_comparison_restatement_source_missing")
            if basis.source_document_id:
                source = catalog.by_id.get(basis.source_document_id)
                if (
                    source is None
                    or source.ticker != basis.ticker
                    or source.filed_at > str(request.as_of)
                    or (confirmed_document and confirmed_document != source.id)
                    or not any(
                        scope.ticker == basis.ticker and source.fiscal_year in scope.report_years
                        for scope in research.companies
                    )
                ):
                    raise PlanRejected("saved_comparison_source_not_eligible")
    validate_plan(
        research,
        request,
        catalog,
        config,
        require_temporal_scope=True,
        inherited_provenance="\n".join(provenance),
        retained_scopes=retained_scopes,
    )
    return result
