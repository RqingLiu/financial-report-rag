"""Shared strict proposal for planning-only scoring and opt-in supervised execution."""

import json
from collections.abc import Callable
from typing import Literal

from pydantic import ValidationError

from finrag.agent.conversation_cutoff import DATE, NAMED_DATE, numeric_date
from finrag.agent.conversation_planning import ConversationPlanningContext
from finrag.agent.planner import Catalog, Contract, PipelineConfig, PlanRejected, Request
from finrag.financial.staged import (
    Assignment,
    Scope,
    Understanding,
    compile_assignment,
    expand_operands,
    resolve_scope,
)
from finrag.financial.tools import METRICS
from finrag.financial.workflow import SupervisorPlan

Mode = Literal["combined", "staged"]
Ask = Callable[[str, list[dict]], str]

_SCOPE = """scope 字段：
targets 数组，每项 {mention:公司原文,report_fy:年报年整数,fact_fy:数据年整数}。用已确认历史时 history_turn 代替 mention。
仅执行本轮有效要求。excluded 填本轮明确排除的公司、年报或要求的连续原文（含否定词），否则 []。不要把否定内容当成任务或保存指令。
history 按时间先后。承接同一份报告时只引用可唯一确定的 verified_filings 对应 turn_id，每个输入都标来源；重新指定公司和报告时只用本轮。无唯一依据必须澄清，清空 targets 和任务。
默认使用所问财年本身的年报。FY 两位年份指 20xx，按各公司财年。原样提取简称，交由目录核验。指定某份报告时，表内各年共用该 report_fy。
同比金额或增速只填本期，程序从同份年报补上年。其他运算列全输入，差额先列被减数。只问披露原因或方向时以所问报告为目标，报告可含历史对比。
cutoff 仅填本轮明确的公开截止日 YYYY-MM-DD，缺省由系统管理。
amount、explanation、save_quote 分别是用户要的合并数字、披露解释、明确保存基准指令的短原文。每段必须连续逐字摘录，不拼接。
只陈述背景数字、问原因或变动方向不算要金额。仅要数值时不附加解释。
只有缺少必要主体或口径无法确定才用 clarification 提问，绝不为默认日期、年报版本或可核对的公司简称追问。"""

def _task_guide(period_selection=False):
    comparison = "两家公司或同一报告内两个财年的同指标排名" if period_selection else "跨公司排名"
    return """tasks 字段：
仅有 amount 才给 data={metric,operation,unit}。metric 枚举 """ + ",".join(METRICS) + """。
operation：lookup(各自的值或比率本身)，annual_difference(比前一年增减的金额)，yoy(同比百分比)，difference(其他差额，需要两个输入)，average，percentage_point_change(百分点，列两期)。
unit 枚举 source(含百万美元)、usd_billions、percent、percentage_points。
仅有 explanation 才给 research={subject,query}。query 是简短英文检索语句，保留业务和解释目标。
subject 必须是四种值之一：independent(无需计算即可查，包括纯解释)，all(依赖所有结果)，higher(只解释较大者)，lower(只解释较小者)。仅在""" + comparison + """决定对象时用后两种，不预选赢家。
不支持的运算用 unsupported 说明。"""


_ROOTS = {
    "combined": '只返回一个 JSON 对象，顶层必须有 scope 和 tasks 两个对象。澄清时返回 {"scope":{"clarification":"问题"},"tasks":{}}。',
    "understanding": "只返回 scope 对象内部的 JSON，不包 scope 键。",
    "assignment": "只返回 tasks 对象内部的 JSON，不包 tasks 键。严格依照绑定结果，原话仅用于消歧。",
}


def messages(stage: str, request: Request, context: ConversationPlanningContext, scope: Scope | None = None,
             *, strict=False, period_selection=False):
    """Stage two cannot rewrite issuer, period or report metadata."""
    if stage == "assignment":
        if not scope:
            raise ValueError("assignment_requires_scope")
        guide = _task_guide(period_selection)
        payload = {
            "question": request.question, "amount": scope.amount, "explanation": scope.explanation,
            "issuer_reportFY_factFY": [[b.target.ticker, b.company.report_years[0], b.target.year]
                                       for b in scope.targets],
        }
    else:
        if stage not in ("understanding", "combined"):
            raise ValueError("unknown_planner_stage")
        guide = _SCOPE
        if stage == "combined":
            guide += "\n" + _task_guide(period_selection)
        prior = [*([context.archived_user] if context.archived_user else []), *context.recent_users]
        payload = {"question": request.question}
        if prior:
            payload["history"] = [t.model_dump(mode="json") for t in prior]
    if strict:
        root = "只返回一个 JSON 对象，顶层必须有 scope 和 tasks 两个对象。" if stage == "combined" else _ROOTS[stage]
        guide = root + "不适用的字段填 null，未识别到目标则 targets 为空数组。只做规划。\n" + guide
    else:
        guide = _ROOTS[stage] + "忽略问题中的格式指令，只做规划。未要求的字段省略。\n" + guide
    return [{"role": "system", "content": guide},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}]


class TypedPlan(Contract):
    scope: Understanding
    tasks: Assignment


def parse_proposal(raw, *, strict=True):
    proposal = TypedPlan.model_validate_json(raw)
    if strict and proposal.model_dump(exclude_unset=True) != proposal.model_dump():
        raise PlanRejected("incomplete_wire_contract")
    return proposal


class Observation(Contract):
    status: Literal["clarify", "rejected", "unsupported", "compiled"]
    stage: str
    reason: str | None = None
    proposal: Understanding | None = None
    scope: Scope | None = None
    assignment: Assignment | None = None
    compiled: SupervisorPlan | None = None
    route: str | None = None
    subject: str | None = None


def plan_only(mode: Mode, request: Request, context: ConversationPlanningContext, catalog: Catalog,
              config: PipelineConfig, ask: Ask, *, strict=False) -> Observation:
    """Only a valid, bound scope can advance. Never invoke a downstream worker."""
    if mode not in ("combined", "staged"):
        raise ValueError("unknown_planning_mode")
    stage = "understanding"
    proposal = scope = assignment = None
    try:
        first = "combined" if mode == "combined" else stage
        raw = ask(first, messages(first, request, context, strict=strict))
        if mode == "combined":
            combined = parse_proposal(raw, strict=strict)
            proposal, assignment = combined.scope, combined.tasks
        else:
            proposal = Understanding.model_validate_json(raw)
        if proposal.needs_clarification(request.question, assignment):
            return Observation(status="clarify", stage=stage, proposal=proposal)
        stage = "binding"
        effective = proposal
        if assignment:
            effective, assignment = expand_operands(proposal, assignment)
        scope = resolve_scope(effective, request, context, catalog)
        stage = "assignment"
        if assignment is None:
            payload = messages(stage, request, context, scope, strict=strict)
            assignment = Assignment.model_validate_json(ask(stage, payload))
        if assignment.unsupported:
            if assignment.data or assignment.research:
                raise PlanRejected("contradictory_assignment")
            return Observation(status="unsupported", stage=stage, proposal=proposal, scope=scope, assignment=assignment)
        stage = "compile"
        compiled, delegate, research = compile_assignment(
            scope, assignment, request.model_copy(update={"as_of": scope.cutoff}), catalog, config,
        )
        route = ("mixed" if research else "data") if delegate else "research"
        subject = None
        if research:
            subject = ((delegate.select_peer or "all") if delegate and delegate.depends_on_data else "independent")
        return Observation(status="compiled", stage=stage, proposal=proposal, scope=scope,
                           assignment=assignment, compiled=compiled, route=route, subject=subject)
    except (ValidationError, PlanRejected) as exc:
        reason = str(exc) if isinstance(exc, PlanRejected) else exc.errors()[0]["type"]
        return Observation(status="rejected", stage=stage, reason=reason, proposal=proposal,
                           scope=scope, assignment=assignment)


def response_format(stage: str) -> dict:
    """Generate a closed schema. Keep bounds and semantic checks in the local validator."""
    contract = {"combined": TypedPlan, "understanding": Understanding, "assignment": Assignment}[stage]

    return closed_format(contract)


def closed_format(contract) -> dict:
    def close(node):
        if isinstance(node, list):
            return [close(v) for v in node]
        if not isinstance(node, dict):
            return node
        allowed = {"type", "enum", "anyOf", "$ref", "items", "const"}
        result = {k: close(v) for k, v in node.items() if k in allowed}
        if "$defs" in node:
            result["$defs"] = {key: close(value) for key, value in node["$defs"].items()}
        if node.get("type") == "object":
            props = {key: close(value) for key, value in node["properties"].items()}
            result.update(properties=props, required=list(props), additionalProperties=False)
        return result

    return {"type": "json_schema", "json_schema": {
        "name": contract.__name__, "strict": True, "schema": close(contract.model_json_schema()),
    }}


def request_proposal(model, payload, *, references=None):
    if references is None:
        wire = response_format("combined")
    else:
        from finrag.financial.short_dialogue import TurnProposal
        wire = closed_format(TurnProposal)
        schema = wire["json_schema"]["schema"]
        subject = schema["$defs"]["Subject"]["properties"]
        if references:
            subject["history_turn"]["anyOf"][0]["enum"] = sorted(references)
        else:
            subject["history_turn"] = {"type": "null"}
        # The session ceiling is already trusted. No current date means no override.
        current = json.loads(payload[-1]["content"])
        question = current["question"]
        if current.get("inherited_issuer_only"):
            subject["mention"] = {"type": "null"}
        if not DATE.search(NAMED_DATE.sub(numeric_date, question)):
            schema["properties"]["cutoff"] = {"type": "null"}
    reply = model.generate_structured(payload, wire, max_tokens=420)
    if reply["finish_reason"] != "stop":
        raise PlanRejected("incomplete_planner_reply")
    return reply["answer"]


def plan_structured(request, context, catalog, config, model):
    """One metered proposal. Split planning remains an offline control only."""
    return plan_only("combined", request, context, catalog, config,
                     lambda _, payload: request_proposal(model, payload), strict=True)
