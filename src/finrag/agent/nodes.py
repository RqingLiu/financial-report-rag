"""Stage adapters reuse existing algorithms; nodes return typed business-state updates."""

import json

from langgraph.runtime import Runtime

from finrag.agent.planner import Plan, plan_request, validate_plan
from finrag.agent.regroup import regroup
from finrag.agent.scope_gate import standalone_scope_reply
from finrag.agent.state import Outcome, RunContext, RunState
from finrag.answering.calculations import CALCULATION_VERSION, prepare_calculations
from finrag.answering.generation import (
    ANSWER_PROMPT,
    ANSWER_VERSION,
    CONCLUSION_FIRST_GUIDANCE,
    PRECISION_ANSWER_PROMPT,
    PRECISION_ANSWER_VERSION,
    generate_answer,
)
from finrag.core.config import ROOT
from finrag.core.files import digest
from finrag.retrieval.search import PlannedRetriever, rank_records
from finrag.retrieval.selection import select_context


def catalog(state: RunState, runtime: Runtime[RunContext]):
    ctx, request = runtime.context, state["request"]
    with ctx.trace.stage("scope_gate", {"question": request.question}) as stage:
        reply = standalone_scope_reply(request.question)
        stage["outputs"] = {"route": "scope_reply" if reply else "check_filing_catalog"}
    if reply:
        plan = Plan(
            action="insufficient_evidence",
            as_of=request.as_of,
            companies=[],
            period_basis="mixed",
            needs=[],
            tasks=[],
            limitations=[reply],
            period_interpretation="Out of scope",
        )
        ctx.data.update(
            plan=plan.model_dump(mode="json"), status="insufficient_evidence", runtime_evidence=[]
        )
        return {"plan": plan, "status": "insufficient_evidence", "outcome": Outcome.INSUFFICIENT}
    if hasattr(ctx.store, "begin_query"):
        ctx.store.begin_query()
    with ctx.trace.stage("catalog_snapshot", {"as_of": str(request.as_of)}) as stage:
        ctx.catalog = ctx.store.catalog()
        snapshot = ctx.catalog.metadata(request.as_of)
        fingerprint = digest(json.dumps(snapshot, sort_keys=True))
        stage["outputs"] = {
            "documents": len(ctx.catalog.filings),
            "fingerprint": fingerprint,
            "catalog": snapshot,
        }
    return {"catalog_fingerprint": fingerprint}


def plan(state: RunState, runtime: Runtime[RunContext]):
    ctx, request = runtime.context, state["request"]
    with ctx.trace.stage("query_plan", {"request": request.model_dump(mode="json")}) as stage:
        if ctx.prepared_plan is not None:
            result = ctx.prepared_plan
            validate_plan(
                result, request, ctx.catalog, ctx.config.pipeline, require_temporal_scope=True
            )
            source = "verified_financial_explanation_handoff" if ctx.explanation_only else "trusted_conversation_handoff"
            event = {"source": source, "model_called": False}
        elif ctx.supervisor_resolution is not None and ctx.conversation_planning is not None:
            from finrag.agent.conversation_planning import validate_conversation_plan

            resolved = ctx.supervisor_resolution
            validate_conversation_plan(resolved, request, ctx.conversation_planning, ctx.catalog, ctx.config.pipeline)
            ctx.data["conversation_resolution"] = resolved.model_dump(
                mode="json", include={"intent", "retained_result_ids"},
            )
            result = resolved.research
            event = {"source": "validated_supervisor_plan", "model_called": False}
        elif ctx.conversation_planning is not None:
            from finrag.agent.conversation_planning import (
                clarification_plan,
                early_conversation_decision,
                plan_conversation_request,
            )

            conversation = ctx.conversation_planning
            resolved, metadata = None, None
            if ctx.conversation_baselines and not (
                ctx.conversation_cutoff and ctx.conversation_cutoff.needs_clarification
            ):
                conversation, resolved, calculation = ctx.conversation_baselines.resolve(
                    request, conversation, ctx.catalog, ctx.store, ctx.control, ctx.trace,
                )
                if calculation is not None:
                    evidence, intent = calculation.pop("evidence"), calculation.pop("intent")
                    stage["outputs"] = {**calculation, "model_called": False}
                    ctx.data.update(
                        status="metadata_answer", metadata_response=calculation, runtime_evidence=evidence,
                        conversation_resolution={
                            "intent": intent.model_dump(mode="json"), "retained_result_ids": [],
                        },
                    )
                    return {"status": "metadata_answer", "outcome": Outcome.ANSWERED}
            if resolved is None:
                resolved, metadata = early_conversation_decision(
                    request, conversation, ctx.conversation_cutoff, ctx.catalog
                )
            if metadata is not None:
                stage["outputs"] = {"source": "filing_metadata", "model_called": False, **metadata}
                ctx.data.update(
                    status="metadata_answer", metadata_response=metadata, runtime_evidence=[]
                )
                return {"status": "metadata_answer", "outcome": Outcome.ANSWERED}
            if resolved is None and ctx.conversation_history is not None:
                conversation, missing = ctx.conversation_history(
                    request, conversation, ctx.catalog, ctx.model, ctx.trace
                )
                if missing:
                    resolved = clarification_plan(
                        request, ["请说明要沿用的是哪项指标、公式或口径。"], missing.reason,
                    )
            if resolved is None:
                resolved, event = plan_conversation_request(
                    request,
                    conversation,
                    ctx.catalog,
                    ctx.config.pipeline,
                    ctx.model,
                    ROOT / "data/cache/plans",
                    focus=ctx.config.conversation_focus,
                    group_scope=ctx.config.group_scope_planning,
                )
                if definition := event.get("comparison_definition"):
                    ctx.data["comparison_definition"] = definition
                if event.get("source") == "segment_margin_followup":
                    ctx.data["segment_margin_reference"] = event["business_reference"]
            else:
                event = {
                    "source": "deterministic_clarification",
                    "model_called": False,
                    "reason": resolved.research.period_interpretation,
                }
            result = resolved.research
            ctx.data["conversation_resolution"] = resolved.model_dump(
                mode="json", exclude={"research"}
            )
            event["conversation_resolution"] = ctx.data["conversation_resolution"]
        else:
            result, event = plan_request(
                request, ctx.catalog, ctx.config.pipeline, ctx.model, ROOT / "data/cache/plans"
            )
        stage["outputs"] = {**event, "validated_plan": result.model_dump(mode="json")}
    ctx.data["original_plan"] = result.model_dump(mode="json")
    ctx.data["plan"] = result.model_dump(mode="json")
    update = {"original_plan": result, "plan": result}
    if result.action != "retrieve":
        ctx.data.update(status=result.action, runtime_evidence=[])
        update.update(
            status=result.action,
            outcome=Outcome.CLARIFY if result.action == "clarify" else Outcome.INSUFFICIENT,
        )
    return update


def regroup_plan(state: RunState, runtime: Runtime[RunContext]):
    ctx, result = runtime.context, state["plan"]
    with ctx.trace.stage("evidence_regroup", {"need_ids": [n.id for n in result.needs]}) as stage:
        result, event = regroup(
            result, ctx.catalog, ctx.config.pipeline, ctx.model, ROOT / "data/cache/regroup"
        )
        stage["outputs"] = {**event, "validated_plan": result.model_dump(mode="json")}
    ctx.data["plan"] = result.model_dump(mode="json")
    return {"plan": result}


def retrieve(state: RunState, runtime: Runtime[RunContext]):
    ctx = runtime.context
    ctx.retriever = PlannedRetriever(
        ctx.store, ctx.embedder, ctx.catalog, ctx.store.index_config, ctx.config.pipeline
    )
    records = ctx.retriever.search(state["plan"], ctx.config.pipeline, ctx.trace)
    ctx.data["search_records"] = records
    return {"records": records}


def fuse(state: RunState, runtime: Runtime[RunContext]):
    ctx, records = runtime.context, state["records"]
    config = (
        ctx.config.pipeline.model_copy(update={"fts_weight": 1.0})
        if ctx.config.coarse_policy == "hybrid_replace"
        else ctx.config.pipeline
    )
    with ctx.trace.stage(
        "fusion",
        {
            "rrf_c": config.rrf_c,
            "coarse_policy": ctx.config.coarse_policy,
            "lexical_weight": config.fts_weight,
            "search_count": len(records),
        },
    ) as stage:
        ranked, provenance = rank_records(records, config)
        raw = len(ranked)
        ranked = ranked[: ctx.config.pipeline.max_unique_candidates]
        stage["outputs"] = {
            "raw_candidates": raw,
            "retained": len(ranked),
            "provenance": provenance,
            "ranked_hits": [h.model_dump() for h in ranked],
        }
    return {"ranked": ranked}


def research_input(ctx, plan):
    if not ctx.explanation_only:
        return ctx.data
    question = "；".join(need.description for need in plan.needs)
    return {**ctx.data, "inputs": {**ctx.data["inputs"], "original_question": question}}


def context(state: RunState, runtime: Runtime[RunContext]):
    ctx = runtime.context
    selected, _texts, evidence, meta = select_context(
        research_input(ctx, state["plan"]),
        state["plan"],
        state["ranked"],
        ctx.retriever.store,
        ctx.catalog,
        ctx.config,
        ctx.model,
        ctx.ce,
        ctx.trace,
    )
    ctx.data["runtime_evidence"] = evidence
    ctx.data["retrieval"] = {
        "candidate_hits": list(
            {h["chunk"]["id"]: h for r in state["records"] for h in r["hits"]}.values()
        ),
        "ranked_hits": [h.model_dump() for h in state["ranked"]],
        "final_hits": [h.model_dump() for h in selected],
        "metadata": meta,
    }
    status = "retrieved" if evidence else "insufficient_evidence"
    ctx.data["status"] = status
    return {"selected": selected, "evidence": evidence, "context_metadata": meta, "status": status}


def evidence_gate(state: RunState, runtime: Runtime[RunContext]):
    # Availability is deliberately not a claim of semantic sufficiency.
    with runtime.context.trace.stage("evidence_gate", {"items": len(state["evidence"])}) as stage:
        stage["outputs"] = {"route": "generate" if state["evidence"] else "insufficient_evidence"}
    if not state["evidence"]:
        return {"evidence_status": "empty", "outcome": Outcome.INSUFFICIENT}
    return {"evidence_status": "available_unverified", "outcome": Outcome.RETRIEVED}


def calculate(state: RunState, runtime: Runtime[RunContext]):
    ctx = runtime.context
    answer_prompt = PRECISION_ANSWER_PROMPT
    if ctx.config.conversation_focus and ctx.conversation_planning is not None:
        answer_prompt += CONCLUSION_FIRST_GUIDANCE
    with ctx.trace.stage("calculation_prepare", {"version": CALCULATION_VERSION}) as stage:
        result, audit = prepare_calculations(
            ctx.data,
            ctx.model,
            full_prompt_tokens=ctx.config.full_prompt_tokens,
            answer_prompt=answer_prompt,
            compact_payload=ctx.config.compact_answer_payload,
        )
        ctx.data["calculation_results"] = result
        stage["outputs"] = audit
    return {"calculation_results": result}


def answer(state: RunState, runtime: Runtime[RunContext]):
    ctx, request = runtime.context, state["request"]
    with ctx.trace.stage(
        "generation",
        {
            "request": request.model_dump(mode="json"),
            "evidence_ids": [e["citation"] for e in state["evidence"]],
        },
    ) as stage:
        from finrag.answering.segment_margin import verified_segment_margin

        result = (
            verified_segment_margin(ctx.data, ctx.store.block_payloads)
            if ctx.data.get("segment_margin_reference")
            else None
        )
        verification_failure = None
        if (
            result is None and ctx.conversation_planning is not None
            and (
                ctx.config.verified_segment_change or ctx.config.verified_inventory_bridge
                or ctx.config.verified_inventory_days or ctx.config.verified_revenue_growth
            )
        ):
            from psycopg import Error

            from finrag.answering.inventory_bridge import verified_inventory_bridge
            from finrag.answering.inventory_days import verified_inventory_days
            from finrag.answering.revenue_growth import verified_revenue_growth
            from finrag.answering.segment_change import verified_segment_change

            inputs = ctx.data, ctx.conversation_planning, ctx.catalog, ctx.store.block_payloads
            try:
                if ctx.config.verified_segment_change:
                    result = verified_segment_change(*inputs)
                if result is None and ctx.config.verified_inventory_bridge:
                    result = verified_inventory_bridge(*inputs)
                if result is None and ctx.config.verified_inventory_days:
                    result = verified_inventory_days(*inputs)
                if result is None and ctx.config.verified_revenue_growth:
                    result = verified_revenue_growth(*inputs, store=ctx.store)
            except Error:
                verification_failure = "source_blocks_unavailable"
        if result is None:
            system_prompt = PRECISION_ANSWER_PROMPT if ctx.config.calculation_tool else ANSWER_PROMPT
            prompt_version = PRECISION_ANSWER_VERSION if ctx.config.calculation_tool else ANSWER_VERSION
            if ctx.explanation_only:
                from finrag.financial.explanation import GUIDANCE, PROMPT_VERSION

                system_prompt = ANSWER_PROMPT + GUIDANCE
                prompt_version = f"{ANSWER_VERSION}-{PROMPT_VERSION}"
            elif ctx.supervisor_resolution is not None:
                system_prompt += (
                    "\n只交付本轮原问及计划中用户实际要求的结果。单项取数直接给定值、"
                    "范围和来源。除非用户要求解释或对比，省略其他财年、分部、指标和原因。"
                    "无法核实请求的分部或期间时，直接说明缺项，只举必要的披露口径作区分。"
                    "金额优先保留来源中的币种和金额数量级。除非用户明确要求，避免额外换算。"
                )
                prompt_version = f"{prompt_version}-supervisor-research-v1"
            result = generate_answer(
                research_input(ctx, state["plan"]),
                ctx.model,
                full_prompt_tokens=ctx.config.full_prompt_tokens,
                system_prompt=system_prompt,
                prompt_version=prompt_version,
                conclusion_first=ctx.config.conversation_focus and ctx.conversation_planning is not None,
                inline_calculation=ctx.config.inline_calculation and not ctx.explanation_only,
                compact_payload=ctx.config.compact_answer_payload,
            )
        stage["outputs"] = result if not verification_failure else {
            **result, "verified_change": verification_failure,
        }
        ctx.data["generation"] = result
    ctx.data["status"] = "generated"
    return {"generation": result, "status": "generated"}


def validate(state: RunState, runtime: Runtime[RunContext]):
    # generate_answer already enforces shape and citation IDs. Do not add a new judge.
    sections = state["generation"].get("structured_answer", {}).get("sections", [])
    partial = any(s["status"] != "supported" for s in sections)
    return {"outcome": Outcome.PARTIAL if partial else Outcome.ANSWERED}
