from decimal import Decimal
from typing import Literal

from pydantic import Field, PrivateAttr, model_validator

from finrag.agent.planner import Contract, PipelineConfig
from finrag.agent.policy import RunPolicy


class ServingConfig(Contract):
    # Set only by the trusted local server launcher. Profiles and request JSON cannot raise it.
    _browser_chat: Literal["deepseek", "terra"] = PrivateAttr(default="deepseek")
    _browser_account: str | None = PrivateAttr(default=None)
    _browser_limit: Decimal | None = PrivateAttr(default=None)
    run_policy: RunPolicy = Field(default_factory=RunPolicy)
    engine: Literal["langgraph", "sequential"] = "langgraph"
    pipeline: PipelineConfig = Field(default_factory=lambda: PipelineConfig(fts_weight=0))
    namespace: str = Field(default="finrag_live_ready", pattern=r"^finrag_live(?:_[a-z0-9]+)?$")
    vector_search: Literal["exact", "hnsw", "ivfflat"] = "hnsw"
    financial_facts_version: Literal["annual-facts-v2", "annual-facts-v3"] = "annual-facts-v2"
    hnsw_ef_search: int = Field(default=100, ge=20, le=1000)
    ann_max_scan: int = Field(default=20000, ge=100, le=1000000)
    ivf_probes: int = Field(default=10, ge=1, le=1000)
    ivf_max_probes: int = Field(default=100, ge=1, le=10000)
    lexical: Literal["fts", "bm25"] = "bm25"
    coarse_policy: Literal["dense", "hybrid_replace"] = "dense"
    sql_timeout_ms: int = Field(default=5000, ge=100, le=60000)
    regroup: bool = False
    reranker: Literal["none", "llm", "crossencoder"] = "llm"
    rerank_min_context_grade: int = Field(default=1, ge=1, le=4)
    rerank_budget_fallback: bool = False
    rerank_compact_response: bool = False
    rerank_compact_lines: bool = False
    rerank_verified_partial_reuse: bool = False
    calculation_tool: bool = False
    inline_calculation: bool = False
    verified_segment_change: bool = False
    verified_inventory_bridge: bool = False
    verified_inventory_days: bool = False
    verified_cash_flow_basis: bool = False
    verified_revenue_growth: bool = False
    verified_market_share_boundary: bool = False
    verified_pinned_business_table: bool = False
    verified_consolidated_followup: bool = False
    verified_temporary_group_reuse: bool = False
    verified_published_segment: bool = False
    verified_segment_attribution: bool = False
    verified_customer_disclosure: bool = False
    compact_answer_payload: bool = False
    claim_delivery: bool = Field(default=False, exclude_if=lambda value: not value)
    conversation_focus: bool = False
    segment_routing: bool = False
    presentation_reuse: bool = False
    group_scope_planning: bool = False
    crossencoder_model: Literal["rerank-3-lite", "rerank-3"] = "rerank-3-lite"
    evidence_tokens: int = Field(default=8000, ge=1000, le=16000)
    full_prompt_tokens: int = Field(default=24000, ge=4000, le=64000)
    max_context_items: int = Field(default=30, ge=1, le=30)
    max_inflight: int = Field(default=2, ge=1, le=16)
    max_raw_bytes: int = Field(default=25000000, ge=10000, le=100000000)
    max_document_chunks: int = Field(default=10000, ge=1, le=100000)
    stop_usd: float = Field(default=5.00, gt=0, le=5.00)

    @model_validator(mode="after")
    def validate_serving_options(self):
        if self.calculation_tool and self.inline_calculation:
            raise ValueError("select one calculation mode")
        if self.rerank_compact_lines and not self.rerank_compact_response:
            raise ValueError("ordered rerank lines require the compact response")
        if self.coarse_policy == "hybrid_replace" and (
            self.pipeline.fts_weight or self.pipeline.collect_fts_for_ablation
        ):
            raise ValueError(
                "hybrid_replace requires base fts_weight=0; it replaces, not adds jobs"
            )
        return self
