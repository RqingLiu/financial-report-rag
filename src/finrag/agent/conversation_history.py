"""Opt-in conversation history recovery inside the scoped research planner."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from pydantic import ValidationError, model_validator

from finrag.agent.conversation_layers import (
    OLD_REFERENCE,
    HistoryDecision,
    HistoryNeed,
    SummaryReceipt,
    bound_recent_context,
    resolve_history,
)
from finrag.agent.conversation_planning import PriorUserTurn
from finrag.agent.planner import Contract
from finrag.agent.state import ConversationTurn
from finrag.ingestion.chunk import token_count

ARCHIVE_TURNS = 24
ARCHIVE_INPUT_TOKENS = 3200

ROUTING_PROMPT = """判断本轮能否仅用原话、近期用户消息和已确认范围解释。
当轮的条件优先。用户明确回指旧定义、指标、公式、单位或排除条件时，
不能用最近聊过的不同定义替代。可执行且不依赖回指时 action=current，need=null。
能绑定旧定义回指的公司和主题时 action=history，need 给 ticker、topic、field，
若有直接支持口径的近期用户回合，填 recent_anchor_id，否则填 null。
公司必须来自允许范围。不能判断时 action=clarify，need=null。不要推测财务数值。
只返回 JSON，字段 action、need。"""
SUMMARY_PROMPT = """仅从给出的旧用户原话查找与请求公司和主题一致的历史定义。
只输出可定位的条目，逐字摘录包含完整定义和限定条件的一段连续 excerpt。
后续纠正比旧定义优先，用 supersedes 指向原定义的回合 ID。保留更正关系。
不得补充财报事实、计算结果、假定的口径或推断的公司。模糊时输出空列表。
返回 JSON 字段 through_sequence、anchors。每个 anchor 包含 turn_id、ticker、
topic、field、excerpt、supersedes。"""
OPENING_REFERENCE = ("开头", "第一轮", "最早", "at the start", "at the beginning", "first turn")


class HistoryRoute(Contract):
    action: Literal["current", "history", "clarify"]
    need: HistoryNeed | None

    @model_validator(mode="after")
    def route_matches_need(self):
        if (self.action == "history") != (self.need is not None):
            raise ValueError("invalid_history_route")
        return self


def model_receipt(model, prompt, payload, contract, purpose, *, output_tokens, input_tokens):
    content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if token_count(content) > input_tokens or len(content.encode()) > input_tokens * 5:
        return None
    response = model.generate(
        [{"role": "system", "content": prompt}, {"role": "user", "content": content}],
        max_tokens=output_tokens, json_object=True, purpose=purpose,
    )
    if response.get("finish_reason") != "stop":
        return None
    try:
        return contract.model_validate_json(response.get("answer", ""))
    except ValidationError:
        return None


@dataclass(frozen=True)
class HistoryRecovery:
    mode: Literal["window", "summary"]
    turn: ConversationTurn
    recent: tuple[ConversationTurn, ...]
    read_older: Callable[[int, int], list[ConversationTurn]]

    @staticmethod
    def applies(question):
        return OLD_REFERENCE.search(question) is not None

    def __call__(self, request, context, catalog, model, trace):
        context, used_tokens = bound_recent_context(context)
        if context.comparison_status == "available" or not self.applies(request.question):
            return context, None
        with trace.stage("conversation_history", {"mode": self.mode, "window_proxy_tokens": used_tokens}) as span:
            visible_ids = {item.turn_id for item in context.recent_users}
            recent = [item for item in self.recent if item.id in visible_ids]
            context, decision = self._resolve(request, context, catalog, model, recent, used_tokens)
            span["outputs"] = decision.model_dump(mode="json")
            return context, decision if decision.route == "clarify" else None

    def _resolve(self, request, context, catalog, model, recent, used_tokens):
        scope = request.confirmed_context or {}
        explicit = catalog.mentions(request.question)
        confirmed = {c["ticker"] for c in scope.get("companies") or []}
        if ticker := scope.get("ticker"):
            confirmed.add(ticker)
        allowed = (explicit or confirmed or catalog.companies.keys()) - set(
            scope.get("excluded_tickers", [])
        )
        receipt = model_receipt(
            model, ROUTING_PROMPT,
            {
                "question": request.question, "as_of": str(request.as_of),
                "companies": sorted(allowed), "scope": scope,
                "recent": [entry.model_dump() for entry in context.recent_users],
            },
            HistoryRoute, "conversation_history_route", output_tokens=256, input_tokens=2700,
        )
        if receipt is None or receipt.action == "clarify":
            return context, HistoryDecision(route="clarify", reason="history_reference_unresolved")
        if receipt.action == "current":
            return context, HistoryDecision(route="window", reason="current_request_complete")
        need = receipt.need
        if need.ticker not in allowed or (confirmed and need.ticker not in confirmed):
            return context, HistoryDecision(route="clarify", reason="history_issuer_unbound")

        @lru_cache(maxsize=1)
        def older(boundary):
            return self.read_older(boundary, ARCHIVE_TURNS)

        def summarize(through):
            rows = older(through + 1)
            if (
                through > ARCHIVE_TURNS and (not rows or rows[0].sequence > 1)
                and any(term in request.question.casefold() for term in OPENING_REFERENCE)
            ):
                return None
            return model_receipt(
                model, SUMMARY_PROMPT,
                {
                    "through_sequence": through, "need": need.model_dump(),
                    "turns": [
                        {"id": t.id, "quote": t.input.raw_message} for t in rows
                    ],
                },
                SummaryReceipt, "conversation_history_summary",
                output_tokens=512, input_tokens=ARCHIVE_INPUT_TOKENS,
            )

        decision = resolve_history(
            self.turn, recent, need, summary=summarize if self.mode == "summary" else None,
            older=older if self.mode == "summary" else None,
            available_summary_tokens=min(600, 2000 - used_tokens),
        )
        if decision.anchor_id:
            records = older(min(t.sequence for t in recent)) if decision.route == "summary" else recent
            origin = next(t for t in records if t.id == decision.anchor_id)
            issuers = catalog.mentions(origin.input.raw_message)
            intent = origin.result.resolved_intent if origin.result else None
            if (issuers or set(intent.tickers if intent else [])) != {need.ticker}:
                return context, HistoryDecision(
                    route="clarify", reason="history_anchor_issuer_unverified",
                    summary_checked=decision.summary_checked,
                )
        if decision.route == "summary":
            context = context.model_copy(update={
                "archived_user": PriorUserTurn(turn_id=decision.anchor_id, question=decision.excerpt),
            })
        if decision.anchor_id:
            context = context.model_copy(update={
                "required_history_turn_id": decision.anchor_id, "history_ticker": need.ticker,
            })
        return context, decision
