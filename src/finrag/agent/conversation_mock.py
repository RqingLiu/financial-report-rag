"""Declared synthetic scenarios. This is not an NLP planner or real filing analysis."""

import sys
from contextlib import contextmanager
from copy import deepcopy
from uuid import uuid4

from finrag.agent.conversation import MemoryView, PreparedTurn, Resolution, RetrievalDecision
from finrag.agent.conversation_evidence import (
    GapJob,
    SourceBlock,
    merge_references,
    validate_gaps,
    validate_reference,
)
from finrag.agent.planner import Request
from finrag.agent.state import EvidenceRef, PendingClarification, TurnResult
from finrag.core.files import digest
from finrag.core.tracing import callsite

# These are test receipts, not production rules or a financial query/answer dataset.
SCENARIOS = [
    {
        "message": "DEMO 的收入怎么样？",
        "label": "1 · 提问并澄清",
        "scope_patch": {},
        "kind": "research",
    },
    {
        "message": "看 FY2024。",
        "label": "2 · 确认 FY2024",
        "scope_patch": {"set": {"ticker": "DEMO", "report_years": [2024]}},
        "kind": "research",
    },
    {"message": "整理成表格。", "label": "3 · 复用证据", "scope_patch": {}, "kind": "format"},
    {
        "message": "再加 FY2025 对比。",
        "label": "4 · 增量取证",
        "scope_patch": {"set": {"ticker": "DEMO", "report_years": [2024, 2025]}},
        "kind": "research",
    },
    {
        "message": "改看 FY2025。",
        "label": "5 · 修正范围",
        "scope_patch": {"set": {"ticker": "DEMO", "report_years": [2025]}},
        "kind": "research",
    },
    {
        "message": "换个话题，预测明天股价。",
        "label": "6 · 范围外拒答",
        "scope_patch": {"clear": ["ticker", "report_years"]},
        "kind": "unsupported",
    },
]


class FixtureSources:
    def __init__(self):
        self.blocks = {}
        for year, revenue in [(2024, 100), (2025, 120)]:
            text = f"OFFLINE MOCK. DEMO FY{year}: revenue {revenue} million USD; synthetic example, not a real filing."
            b = SourceBlock(
                document_id=f"fixture-DEMO-{year}",
                accession=f"fixture-{year}",
                document_hash=digest(text),
                publication_id=digest("publication:" + text),
                filed_at=f"{year + 1}-02-01",
                ticker="DEMO",
                report_fy=year,
                block_id=f"fixture-block-{year}",
                text=text,
            )
            self.blocks[b.block_id] = b

    def read(self, ref):
        return self.blocks.get(ref.block_id)

    def retrieve(self, year, turn_id):
        b = self.blocks.get(f"fixture-block-{year}")
        if b is None:
            return None
        return EvidenceRef(
            id=f"new-{year}",
            source_turn_id=turn_id,
            document_id=b.document_id,
            accession=b.accession,
            document_hash=b.document_hash,
            publication_id=b.publication_id,
            filed_at=b.filed_at,
            block_id=b.block_id,
            start=0,
            end=len(b.text),
            report_fy=year,
            actual_period=f"FY{year}",
            unit="million",
            currency="USD",
            basis="synthetic",
            quote_hash=digest(b.text),
        )


@contextmanager
def observed(trace, control, name, explanation, inputs, *, skipped=False):
    control.enter_node(name)
    trace.operation_id = control.operation_id
    with trace.stage(name, inputs) as row:
        row["source"] = callsite(sys._getframe(2))
        row["state_before"] = {"stage_inputs": inputs, "control": control.snapshot()}
        row["explanation"] = explanation
        row["skipped"] = skipped
        yield row
        control.check()
        row["inputs"] = deepcopy(row["inputs"])
        row["outputs"] = deepcopy(row["outputs"])
        row["state_after"] = {"stage_outputs": row["outputs"], "control": control.snapshot()}
    trace.operation_id = None


class MockConversationPolicy:
    def __init__(self, repository, owner_id, sources=None):
        self.repository, self.owner_id = repository, owner_id
        self.sources = sources or FixtureSources()

    def prepare(self, conversation, turn):
        scope = turn.input.scope_patch.apply(conversation.scope)
        cutoff = scope.as_of or conversation.default_as_of
        fixture = next((s for s in SCENARIOS if s["message"] == turn.input.raw_message), None)
        kind = fixture["kind"] if fixture else "unsupported"
        years = scope.report_years or []
        unsupported = kind == "unsupported" or scope.ticker not in (None, "DEMO")
        if turn.input.interaction == "topic_switch":
            unsupported = True
        route = (
            "unsupported"
            if unsupported
            else "clarify"
            if not years
            else "transform"
            if kind == "format"
            else "retrieve_missing"
        )
        history = self.repository.history(conversation.id, self.owner_id, limit=100)
        previous = [t.id for t in history if t.eligible_for_context]
        # No history-summary model; source IDs provide audit provenance only.
        return PreparedTurn(
            Request(
                question=turn.input.raw_message,
                as_of=cutoff,
                confirmed_context=scope.model_dump(mode="json", exclude_unset=True),
            ),
            MemoryView(policy_id="fixture-reference-only", version="1", source_turn_ids=previous),
            Resolution(
                policy_id="declared-fixture",
                version="1",
                resolved_question=turn.input.raw_message,
                source_turn_ids=previous[-1:] if turn.input.clarification_id else [],
                reason="声明的离线场景；没有调用改写模型，也不支持任意自然语言理解。",
            ),
            RetrievalDecision(
                policy_id="fixture-route",
                version="1",
                route=route,
                reason="依据当前确认范围及固定场景选择路径；不代表真实 planner 质量。",
            ),
        )

    def __call__(self, prepared, turn, trace, control):
        scope = turn.input.scope_patch.apply(
            self.repository.get(turn.conversation_id, self.owner_id).scope
        )
        route = prepared.decision.route
        if route in {"unsupported", "clarify"}:
            with observed(
                trace,
                control,
                "clarification_gate",
                "先检查缺少的范围或场景边界，提前结束，不检索或生成。",
                {"route": route, "scope": scope.model_dump(mode="json")},
            ) as stage:
                if route == "unsupported":
                    result = TurnResult(
                        outcome="insufficient_evidence",
                        answer="离线 Mock 仅演示上方固定场景；不支持任意财报问题或股价预测，未执行真实检索/模型。",
                        pending_action="clear"
                        if turn.input.interaction == "topic_switch"
                        else "keep",
                    )
                else:
                    pending = PendingClarification(
                        id=uuid4().hex,
                        originating_turn_id=turn.id,
                        scope_revision=turn.input.expected_revision + 1,
                        unresolved_fields=["report_years"],
                        question="想看哪个报告财年？这里使用 DEMO 合成资料，数值不对应真实公司。",
                        options=["看 FY2024。", "改看 FY2025。"],
                        option_patches={
                            s["message"]: s["scope_patch"]
                            for s in SCENARIOS
                            if s["message"] in {"看 FY2024。", "改看 FY2025。"}
                        },
                    )
                    result = TurnResult(
                        outcome="clarification_required",
                        answer=pending.question,
                        pending=pending,
                        pending_action="replace",
                    )
                stage["outputs"] = result.model_dump(mode="json")
            return result
        history = self.repository.history(turn.conversation_id, self.owner_id, limit=100)
        prior = {}
        for old in history:
            for ref in old.result.evidence if old.can_update_context and old.result else []:
                prior[(ref.source_turn_id, ref.block_id, ref.start, ref.end)] = ref
        accepted, checks = [], []
        with observed(
            trace,
            control,
            "validate_reused_evidence",
            "重新读取原文，校验文档/发布版本、哈希、字符范围、截止日与范围；相关性为固定测试判定。",
            {
                "references": [r.model_dump(mode="json") for r in prior.values()],
                "as_of": str(prepared.request.as_of),
            },
        ) as stage:
            for ref in prior.values():
                check = validate_reference(
                    ref, self.sources.read(ref), scope, prepared.request.as_of, relevant=True
                )
                checks.append(check)
                if check["accepted"]:
                    accepted.append((ref, check["text"], True))
            stage["outputs"] = {"checks": checks, "accepted": len(accepted)}
        present = {ref.report_fy for ref, _, _ in accepted}
        jobs = [
            GapJob(
                need_id=f"revenue-{year}",
                description="synthetic revenue",
                tickers=["DEMO"],
                report_years=[year],
            )
            for year in scope.report_years or []
            if year not in present
        ]
        with observed(
            trace,
            control,
            "gap_plan",
            "只为未被有效证据覆盖的财年建立任务，并按同一范围/数量上限检查。",
            {"covered_years": sorted(present), "requested_years": scope.report_years},
        ) as stage:
            validate_gaps(jobs, scope)
            stage["outputs"] = {"jobs": [j.model_dump() for j in jobs]}
        queries = []
        with observed(
            trace,
            control,
            "mock_retrieve",
            "从本地合成资料读取缺项；没有 embedding、ANN 或付费 reranker。",
            {"jobs": [j.model_dump() for j in jobs]},
            skipped=not jobs,
        ) as stage:
            for job in jobs:
                year = job.report_years[0]
                queries.append(f"DEMO FY{year} revenue [fixture lookup]")
                ref = self.sources.retrieve(year, turn.id)
                if ref:
                    check = validate_reference(
                        ref, self.sources.read(ref), scope, prepared.request.as_of, relevant=True
                    )
                    checks.append(check)
                    if check["accepted"]:
                        accepted.append((ref, check["text"], False))
            stage["outputs"] = {
                "search_queries": queries,
                "new_evidence": sum(not x[2] for x in accepted),
                "skip_reason": "全部证据有效，无缺项" if not jobs else None,
            }
        with observed(
            trace,
            control,
            "conversation_context",
            "新旧证据在同一字符预算内去重并重新编号；财年、单位与来源一起保留。",
            {"accepted": len(accepted), "max_characters": 24000},
        ) as stage:
            evidence, citations = merge_references(accepted)
            stage["outputs"] = {
                "citation_map": citations,
                "used_characters": sum(len(x["text"]) for x in citations.values()),
            }
        with observed(
            trace,
            control,
            "mock_answer",
            "直接展示合成证据；此步骤是固定渲染，没有模型调用。",
            {"route": route, "citation_map": citations},
        ) as stage:
            lines = [f"- [{key}] {value['text']}" for key, value in citations.items()]
            if route == "transform":
                lines = ["财年 | 合成来源（单位：million USD）", "--- | ---"] + [
                    f"FY{value['report_fy']} | [{key}] {value['text']}"
                    for key, value in citations.items()
                ]
            answer = (
                "离线合成示例，非真实财报分析。\n\n" + "\n".join(lines)
                if evidence
                else "截至所选日期没有可用的合成证据；无法回答。"
            )
            missing = set(scope.report_years or []) - {e.report_fy for e in evidence}
            if evidence and missing:
                answer += "\n\n缺少可用证据的报告财年：" + ", ".join(map(str, sorted(missing)))
            result = TurnResult(
                outcome=("partial_answer" if missing else "answered")
                if evidence
                else "insufficient_evidence",
                answer=answer,
                evidence=evidence,
                evidence_checks=checks,
                citation_map=citations,
                search_queries=queries,
                pending_action="clear",
            )
            stage["outputs"] = {"answer": answer, "provider_calls": 0, "known_cost_usd": "0"}
        return result
