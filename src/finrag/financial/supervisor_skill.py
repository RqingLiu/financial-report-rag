"""The Supervisor's model proposal and executable task boundaries."""

import json
import re
from dataclasses import dataclass
from typing import Literal

from pydantic import Field, ValidationError, field_validator

from finrag.agent.conversation_planning import ConversationPlan
from finrag.agent.planner import Contract
from finrag.agent.scope import explicit_fiscal_years
from finrag.answering.inventory_bridge import CONSOLIDATED
from finrag.answering.inventory_days import InventoryDaysCall
from finrag.financial.explanation import RESULT_DEPENDENCY, ExplanationHandoff
from finrag.financial.tools import Target, ToolCall


class InventoryProposal(Contract):
    operation: Literal["inventory_days"]
    targets: list[Target] = Field(min_length=1, max_length=3)


class DataProposal(Contract):
    tool: ToolCall | InventoryProposal
    need_ids: list[str] = Field(min_length=1, max_length=6)
    display: Literal["source", "usd_billions"] = "source"
    research_depends_on_data: bool = True
    alternate: ToolCall | None = None


class SupervisorProposal(ConversationPlan):
    data: DataProposal | None = None

    @field_validator("data", mode="before")
    @classmethod
    def unrecognized_tool_keeps_research(cls, value):
        if value is None:
            return None
        try:
            return DataProposal.model_validate(value)
        except ValidationError:
            # A rejected optional tool must not invalidate a usable research plan.
            return None


class WorkerTask(Contract):
    worker: Literal["data", "research"]
    task_id: str
    need_ids: tuple[str, ...]
    depends_on: tuple[str, ...] = ()


class CoverageVerdict(Contract):
    covered_need_ids: list[str] = Field(max_length=16)


COVERAGE_SKILL = """Audit delivery against the original user request, not a generic financial checklist.
Find which supplied need IDs have already been substantially answered by their cited findings.
Keep gaps that would prevent the reader from answering an explicit or necessary part of the request.
A missing granular breakdown, precise attribution, or filing comparison is important only if required to answer it.
Do not look for new evidence, add claims, override source validation, or change amounts.
Return JSON only, {"covered_need_ids": ["id"]}; omit any uncertain or materially incomplete need."""


def review_coverage(question, handoff, draft, accepted, candidates, model):
    needs = {need.id: need for need in handoff.plan.needs}
    parts = {p["need_id"]: p for p in draft.get("structured_answer", {}).get("sections", [])}
    payload = {
        "question": question[:1600],
        "review": [
            {
                "need_id": key, "objective": needs[key].description, "quote": needs[key].source_quote,
                "cited_findings": accepted[key][:1400], "reported_gaps": parts[key].get("missing_evidence", [])[:4],
            }
            for key in candidates[:4] if key in parts and len(accepted[key]) <= 1400
        ],
    }
    if not payload["review"]:
        return set()
    encoded = json.dumps(payload, ensure_ascii=False)
    if len(encoded.encode()) > 14000:
        return set()
    reply = model.generate(
        [{"role": "system", "content": COVERAGE_SKILL},
         {"role": "user", "content": encoded}],
        max_tokens=192, json_object=True, purpose="supervisor_coverage_review",
    )
    if reply["finish_reason"] != "stop":
        return set()
    try:
        covered = set(CoverageVerdict.model_validate_json(reply["answer"]).covered_need_ids)
    except ValidationError:
        return set()
    allowed = {item["need_id"] for item in payload["review"]}
    return covered if covered <= allowed else set()


class SupervisorSkill:
    version = "financial-supervisor-v3"
    purpose = "supervisor_planning"
    response_type = SupervisorProposal
    instructions = """

你也是财报 Supervisor。保留上述完整 research plan 作为可执行的备选方案。
检查本轮每个交付项，根据已确认的财年、历史、实体和指标分配任务。不要复述旧答案或加入本轮未问的任务。
业务范围只保存对应的业务名称。报告分部、终端市场、单独披露与合并披露可在取证目标中说明，避免给业务名称附加说明文字。
遇到此前已绑定的公司、产品和期间，直接保留。追问里的指代如有数个合理对象，但同一报告可以回答共同结论，
先检索并作答，对确实会改变结论的缺失条件再澄清。不要询问已从状态确定的公司、期间或业务。
本应用提供年报研究、已披露事实和受限财务计算。它没有实时股价、估值、预测或买入价功能。
纯估值、买入价或实时行情的问题用 insufficient_evidence，简短说明可提供什么。若同时问到可验证的年报事实，
就保留能作答的部分。找不到前瞻假设时，对既有财务事实作有限解释，不能用历史已入账金额预测损失上限。
可选择 data 字段，将 research.needs 中由一项确定性工具完整覆盖的数字类 need IDs 分配给 Data。
允许的 operation 由 JSON schema 限制。lookup 查合并财年指标。difference 为第一个目标减第二个，
yoy 的目标依次是本期和前期，gross_margin 是毛利除以营收，fcf 是经营现金流减现金购建固定资产。
lookup、difference、yoy 只支持 revenue、gross_profit、net_income、operating_cash_flow、cash_ppe、inventory。
inventory_days 按期初/期末平均库存除以营业成本并乘财年实际天数，限单公司、连续合并财年，
用 intent.metric=inventory_days；只计算这一个指标时可以委派。解释也需交付时保留完整研究计划。
指标不在这个范围时 data=null，例如经营利润、分部利润和市场份额。
只有可以确定合并口径、事实财年和公式时选择 Data；intent.business_scope 填 consolidated，
intent.metric 使用 tool.metric 或对应 gross_margin / fcf ID。事实 FY 与年报 FY 不同。
数字与解释分开写 need，分别写 research.tasks；解释应聚焦用户要求的驱动或披露。
研究剩余任务如要按测得的差额、排序、方向进行解释，research_depends_on_data=true；
若只是同公司同财年的独立披露检索，才可以设为 false。仅用户明确要求时采用 usd_billions。
分部、市场规模、季度、不同口径、不同来源版本以及本轮缺失的计算定义留给 Research 或澄清。
data 字段只表达委派。请勿生成 SQL、自己填金额、修改截止日或仅凭模型推断财报来源。
仅问法需要判断是展示同一指标原值、还是计算其变化时，可以附 alternate。它必须沿用
相同公司、财年和指标，只改 lookup / difference / yoy 之一。用户明确要两项时不能用 alternate。
"""


@dataclass(frozen=True)
class Delegation:
    task: ToolCall | InventoryDaysCall
    need_ids: tuple[str, ...]
    report_ids: tuple[str, ...]
    research: ExplanationHandoff | None
    depends_on_data: bool
    usd_billions: bool
    objective: str
    alternate: ToolCall | None


def validate_delegation(resolved, request, context, catalog):
    """Validate the Data projection after the ordinary conversation contract."""
    proposal = getattr(resolved, "data", None)
    if proposal is None or resolved.research.action != "retrieve" or resolved.retained_result_ids:
        return None
    plan, intent, call = resolved.research, resolved.intent, proposal.tool
    metric = (call.metric or call.operation) if isinstance(call, ToolCall) else call.operation
    if not CONSOLIDATED.fullmatch(intent.business_scope or "") or intent.metric != metric:
        return None
    needs = {need.id: need for need in plan.needs}
    delivered = set(proposal.need_ids)
    if len(delivered) != len(proposal.need_ids) or not delivered <= needs.keys():
        return None
    quotes = " ".join(needs[key].source_quote for key in proposal.need_ids)
    if re.search(r"\bQ[1-4]\b|季度|\bquarter(?:ly)?\b", quotes, re.IGNORECASE):
        return None
    if proposal.display == "usd_billions" and not re.search(
        r"十亿美元|\busd billions\b|\bbillions of dollars\b", request.question, re.IGNORECASE,
    ):
        return None
    alternate = proposal.alternate
    alternate_ops = {"lookup", "difference", "yoy"}
    if alternate is not None and (
        not isinstance(call, ToolCall) or alternate.targets != call.targets or alternate.metric != call.metric
        or call.operation == alternate.operation
        or not {call.operation, alternate.operation} <= alternate_ops
    ):
        return None
    verified_source = catalog.issuer_text(quotes, request.as_of)
    explicit_issuers = catalog.mentions(verified_source)
    target_issuers = {target.ticker for target in call.targets}
    current = explicit_fiscal_years(request.question)
    mentioned = explicit_fiscal_years(quotes)
    focus = context.latest_focus
    inherits = focus is not None and context.latest_focus_turn_id in intent.history_source_turn_ids
    allowed = current or (set(focus.fact_years) if inherits else set())
    if call.operation == "yoy" and allowed:
        allowed = allowed | {year - 1 for year in allowed}
    if (
        not allowed or (explicit_issuers and explicit_issuers != target_issuers)
        or target_issuers != set(intent.tickers) or catalog.business_mentions(quotes, request.as_of)
        or (mentioned and not mentioned <= {target.year for target in call.targets})
        or any(target.year not in allowed or target.year not in intent.fact_years for target in call.targets)
    ):
        return None
    confirmed = request.confirmed_context or {}
    pinned = confirmed.get("report_document_id")
    if pinned:
        report_ids = (pinned,)
    else:
        # Respect explicit report restrictions without treating fact FY as a filing restriction.
        report_scoped = bool(confirmed.get("companies") or confirmed.get("report_years")
                             or plan.period_basis == "report_fy")
        report_ids = tuple(sorted({
            key for company in plan.companies for key in catalog.documents(company, request.as_of)
        })) if report_scoped else ()
        if report_scoped and not report_ids:
            return None
    residual = [need for need in plan.needs if need.id not in delivered]
    if isinstance(call, InventoryProposal):
        if residual or len(target_issuers) != 1 or proposal.display != "source":
            return None
        ticker, = target_issuers
        try:
            call = InventoryDaysCall(
                ticker=ticker, fact_years=tuple(sorted(t.year for t in call.targets)), as_of=request.as_of,
                history_source_turn_id=context.latest_focus_turn_id if inherits and not current else None,
            )
        except ValidationError:
            return None
    handoff = None
    if residual:
        residual_ids = {need.id for need in residual}
        task_ids = {task.id for task in plan.tasks if residual_ids.intersection(task.need_ids)}
        tasks = []
        removed_dependency = False
        for task in plan.tasks:
            kept = [key for key in task.need_ids if key in residual_ids]
            if not kept:
                continue
            dependencies = [key for key in task.depends_on if key in task_ids]
            removed_dependency |= len(dependencies) != len(task.depends_on)
            narrowed = task.model_copy(update={"need_ids": kept, "depends_on": dependencies})
            if len(kept) != len(task.need_ids):
                # Start from the planner's remaining objectives, so a fused numeric
                # lookup cannot remain as a separate deliverable in Research.
                scope = " ".join(
                    f"{c.ticker} {' '.join(f'FY{year}' for year in c.report_years)}"
                    for c in plan.companies if c.ticker in task.tickers
                )
                objective = "; ".join(needs[key].description for key in kept)
                narrowed = narrowed.model_copy(update={"dense_queries": [f"{scope} {objective}"]})
            tasks.append(narrowed)
        # Keep citations eligible for each individual Research need.
        company_docs = {
            c.ticker: frozenset(catalog.documents(c, request.as_of)) for c in plan.companies
        }
        documents = {
            need.id: frozenset(
                key for task in tasks if need.id in task.need_ids for ticker in task.tickers
                for key in company_docs[ticker] if not report_ids or key in report_ids
            ) for need in residual
        }
        if not all(documents.values()):
            return None
        handoff = ExplanationHandoff(
            plan.model_copy(update={"needs": residual, "tasks": tasks}),
            documents, {key: () for key in documents}, metric,
        )
    depends = proposal.research_depends_on_data or (handoff is not None and removed_dependency) or any(
        RESULT_DEPENDENCY.search(need.source_quote) for need in residual
    )
    return Delegation(
        call, tuple(proposal.need_ids), report_ids, handoff, depends,
        proposal.display == "usd_billions", quotes, alternate,
    )
