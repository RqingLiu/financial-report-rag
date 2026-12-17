"""Fixed implementation references, never a general file-reading endpoint."""

import ast
import hashlib
from pathlib import Path

from fastapi import HTTPException

SOURCE_ROOT = Path(__file__).resolve().parents[1]
# One registry serves the node labels, code map and bounded source viewer.
COMPONENTS = {
    "understand": [
        ("financial/staged.py", "strict_plan", "按顺序理解问题、绑定范围并检查任务"),
        ("financial/staged.py", "understand", "模型提出可验证的财务和研究任务"),
        ("financial/short_dialogue.py", "conversation_messages", "构造经过筛选的历史与本轮问题"),
    ],
    "resolve_scope": [
        ("financial/staged.py", "bind", "把主体、财年与指定报告绑定"),
        ("financial/short_dialogue.py", "bind_with_review", "处理追问中的历史引用"),
    ],
    "assign": [
        ("financial/staged.py", "assign", "生成 Worker 契约"),
        ("financial/staged.py", "compile_assignment", "检查工具、报告范围和依赖"),
    ],
    "verify_selection": [
        ("financial/staged.py", "check_returns", "核对比较结果对应的年报、公司及财年"),
    ],
    "supervisor_review": [
        ("financial/short_dialogue.py", "decide", "只允许在当前计划内补足缺口"),
    ],
    "financial_plan": [
        ("financial/workflow.py", "plan_node", "在派发前绑定财年、公司和财务任务"),
        ("financial/workflow.py", "propose_tasks", "使用模型规划并校验财务与研究任务"),
        ("financial/supervisor_skill.py", "validate_delegation", "核验模型提出的工具、财年、需求与证据范围"),
        ("financial/workflow.py", "choose_dispatch", "复用已核实的会话焦点和登记的财务工具"),
        ("answering/inventory_days.py", "bind_inventory_days", "绑定库存周转天数的公司、财年、截止日和会话来源"),
    ],
    "supervisor": [
        ("financial/workflow.py", "dispatch_node", "根据依赖决定单 Worker、串行或并行"),
        ("financial/explanation.py", "prepare_independent_disclosure", "在取数前验证独立财报披露任务"),
        ("financial/workflow.py", "record_route", "记录必需交付项、历史来源和工具入参"),
    ],
    "financial_tool_route": [
        ("financial/workflow.py", "FinancialTurnExecutor", "单 Agent 工具对照和候选图入口"),
    ],
    "financial_data": [
        ("financial/workflow.py", "run_data", "运行限定的财务工具"),
        ("financial/store.py", "read_facts", "参数化 SQL 和披露截止日过滤"),
        ("financial/tools.py", "execute_tool", "校验事实并执行 Decimal 公式"),
        ("financial/tools.py", "comparative_fact", "核对同一份年报的前一年比较列"),
        ("financial/inventory_turnover.py", "run_inventory_days", "校验已发布报表、定位操作数并计算周转天数"),
    ],
    "financial_data_select": [
        ("financial/data_agent.py", "select_tool", "从已核验的操作候选中选择工具，口径不明确时交还 Supervisor"),
    ],
    "financial_review_data": [
        ("financial/workflow.py", "review_data_node", "Supervisor 核对 Data 回执并决定 Research 是否只解释"),
        ("financial/tools.py", "valid_receipt", "复核任务、期间、单位和计算结果"),
        ("financial/workflow.py", "review_inventory_result", "复核库存周转天数回执的公式、口径和来源"),
    ],
    "supervisor_critic": [
        ("financial/workflow.py", "critic_node", "核对原问、两份回执和原文，只返回复核意见"),
    ],
    "supervisor_evidence_write": [
        ("agent/conversation.py", "ExistingTurnExecutor.collect_evidence", "Research 返回带来源的证据，不生成草稿"),
        ("financial/workflow.py", "_write_evidence", "Supervisor 直接依据年报原文写解释并校验"),
        ("financial/synthesis.py", "Delivery.parse_evidence", "逐条绑定引文，校验目标财年和缺项"),
        ("financial/claim_validation.py", "covered_comparison", "识别已由 Data 核算的重复比较"),
        ("financial/claim_validation.py", "source_attribution", "核实归因原句和比较期间"),
    ],
    "supervisor_research_answer": [
        ("agent/conversation.py", "ExistingTurnExecutor.write_from_evidence", "Supervisor 接收证据后生成研究回答"),
    ],
    "supervisor_synthesis": [
        ("financial/synthesis.py", "prepare_delivery", "冻结财务结果、范围和完整的解释证据"),
        ("financial/synthesis.py", "Delivery.parse", "核验解释逐条引用的原文和目标财年"),
    ],
    "financial_join": [
        ("financial/workflow.py", "supervise", "接收并核对返回结果，决定下一步"),
        ("financial/workflow.py", "join", "对照用户要求汇合数值与财报解释"),
        ("financial/workflow.py", "finalize_response", "交付已核对的结果或说明缺少哪些财务证据"),
    ],
    "financial_research": [
        ("financial/workflow.py", "run_research", "把解释任务交给已有财报研究链路"),
    ],
    "resource_setup": [
        ("serving/runtime.py", "query", "图外资源初始化、清理和失败终态"),
        ("serving/resources.py", "resources", "创建并最终关闭数据库及模型客户端"),
    ],
    "execution_policy": [
        ("agent/policy.py", "RunControl", "全请求预算、attempt、deadline与取消"),
        ("providers/llm.py", "Budget.reserve", "唯一账本中的请求/批次/累计金额及答案预留"),
        ("providers/llm.py", "_ChatClient._complete", "按模型单价预留费用，核对实际 Token 并结算"),
        ("providers/llm.py", "PaidClient.post", "付费尝试、HTTP时限和保守结算"),
    ],
    "scope_gate": [
        ("agent/scope_gate.py", "standalone_scope_reply", "独立请求在查财报目录前做窄范围检查")
    ],
    "evidence_gate": [("agent/nodes.py", "evidence_gate", "无证据时停止生成")],
    "catalog_snapshot": [
        (
            "retrieval/store.py",
            "LiveStore.catalog",
            "读取已发布索引的年报元数据：documents JOIN publications",
        ),
        ("agent/planner.py", "Catalog.metadata", "按披露截止日整理公司与报告财年"),
    ],
    "query_plan": [
        ("agent/planner.py", "plan_request", "构造提示、调用模型、缓存与一次修复"),
        (
            "agent/conversation_planning.py",
            "plan_conversation_request",
            "读取会话历史与任务焦点，输出独立意图和检索计划",
        ),
        ("agent/planner.py", "validate_plan", "校验公司、财年、证据需求与任务预算"),
        ("agent/scope.py", "report_year_constraints", "提取显式财年范围与排除条件"),
        ("providers/llm.py", "DeepSeek.generate", "共享 DeepSeek API 适配与计费"),
    ],
    "evidence_regroup": [("agent/regroup.py", "regroup", "可选的证据目标任务重组")],
    "embed_queries": [
        (
            "retrieval/search.py",
            "PlannedRetriever.search",
            "准备子查询、去重并调用 query embedding",
        ),
        (
            "providers/voyage.py",
            "DocumentEmbedder._request",
            "Voyage embedding API、用量和维度校验",
        ),
    ],
    "retrieve": [
        (
            "retrieval/store.py",
            "LiveStore.search",
            "执行带文档与披露日期过滤的 pgvector / 词法检索",
        ),
        (
            "retrieval/search.py",
            "PlannedRetriever.search",
            "按 query × 公司 / 财年执行搜索并记录命中",
        ),
        ("retrieval/search.py", "prepare_searches", "从 QueryPlan 编译实际搜索任务"),
    ],
    "fusion": [("retrieval/search.py", "rank_records", "RRF 融合、去重与任务 / 分组交错排序")],
    "rerank": [
        ("retrieval/rerank.py", "grade_candidates", "LLM 精排：分批提示、缓存、评分校验"),
        (
            "retrieval/evidence.py",
            "candidates_for_rerank",
            "把候选原文整理为带来源与行号的精排输入",
        ),
        ("retrieval/selection.py", "select_context", "截取粗排 Top80，选择实际 reranker 分支"),
        ("providers/llm.py", "DeepSeek.generate", "共享 DeepSeek API 适配；缓存未命中时真实请求"),
    ],
    "context_build": [
        ("retrieval/evidence.py", "select_reranked", "按相关性、来源去重与 token 预算选证据"),
        ("retrieval/selection.py", "select_context", "串联精排与上下文构建"),
    ],
    "generation": [
        ("answering/generation.py", "generate_answer", "生成答案，校验 need 与引用结构"),
        ("answering/generation.py", "answer_messages", "将问题、计划和最终证据构建成生成输入"),
        ("answering/segment_change.py", "verified_segment_change", "按已引用的完整年报表计算年度金额变化"),
        ("answering/inventory_bridge.py", "verified_inventory_bridge", "依据年报表核算库存减记对毛利的跨期净影响"),
        ("answering/inventory_days.py", "verified_inventory_days", "用相邻实际财年末计算库存周转天数"),
        ("answering/revenue_growth.py", "verified_revenue_growth", "核对跨年表格口径、基数和年度同比"),
        ("providers/llm.py", "DeepSeek.generate", "共享 DeepSeek API 适配与计费"),
    ],
    "llm_call": [
        ("providers/traced.py", "TracedModel.generate", "记录模型调用 span"),
        ("providers/llm.py", "DeepSeek.generate", "发起真实模型请求并登记用量"),
    ],
    "crossencoder": [
        ("providers/voyage.py", "CrossEncoder.rank", "可选的专用 Voyage reranker，默认未启用")
    ],
    "agent_state": [
        ("agent/state.py", "RunState", "每次请求的业务状态"),
        ("agent/policy.py", "RunControl", "节点、调用、费用及取消检查"),
        ("agent/graph.py", "build_graph", "LangGraph 节点与条件边"),
    ],
    "entry": [
        ("serving/api.py", "create_app", "浏览器 HTTP / SSE 入口"),
        ("serving/runtime.py", "query", "创建资源、执行查询并保存 trace"),
        ("agent/runner.py", "execute", "请求生命周期与 LangGraph 调用入口"),
        ("serving/cli.py", "main", "CLI 与本地服务启动入口"),
        ("core/tracing.py", "Trace.stage", "共享阶段耗时、嵌套关系与源码身份记录"),
    ],
    "ingestion": [
        ("ingestion/publish.py", "ingest_html", "可信 CLI：从 HTML 解析、切块到向量化和原子入库"),
        ("ingestion/parse.py", "parse_html", "解析 HTML 段落、表格与原文位置"),
        ("ingestion/chunk.py", "make_chunks", "结构感知切块与来源跨度"),
        ("retrieval/store.py", "LiveStore.publish", "原子发布文档、块、向量与词法索引"),
    ],
}


COMPONENTS["conversation"] = [
    ("agent/conversation.py", "prepare_research_turn", "构造多轮 planner 输入"),
    (
        "serving/conversations.py",
        "ConversationRepository.recent_history",
        "按序读取指定会话已提交的最近两轮",
    ),
    ("agent/conversation.py", "ExistingTurnExecutor.__call__", "运行共享问答图并投影可持久化结果"),
    ("agent/conversation.py", "build_conversation_graph", "外层 LangGraph prepare / execute_turn"),
    ("agent/conversation.py", "ConversationCoordinator.submit", "fresh turn、统一控制、防重与提交"),
    (
        "serving/conversation_api.py",
        "register_conversations",
        "会话 HTTP / SSE、所有权、取消与读取",
    ),
    ("serving/conversations.py", "ConversationRepository.complete", "原子提交范围、澄清与证据来源"),
]
COMPONENTS["conversation_fixture"] = [
    (
        "agent/conversation_mock.py",
        "MockConversationPolicy.prepare",
        "声明的范围/路由策略，非真实语义模型",
    ),
    (
        "agent/conversation_mock.py",
        "MockConversationPolicy.__call__",
        "逐阶段执行澄清、证据校验、缺项与固定渲染",
    ),
    ("agent/conversation_mock.py", "observed", "实际阶段耗时、输入输出与源码位置"),
]
COMPONENTS["conversation_evidence"] = [
    ("agent/conversation_evidence.py", "validate_reference", "文档/发布/哈希/span/日期/范围验证"),
    ("agent/conversation_evidence.py", "merge_references", "统一预算、去重与 turn-local 引用"),
    ("agent/conversation_evidence.py", "validate_gaps", "有界缺项任务与范围校验"),
    (
        "agent/conversation_evidence.py",
        "PublishedSourceReader.read",
        "现有 LiveStore 只读源文适配，Mock 页面未启用",
    ),
]
COMPONENTS["presentation_reuse"] = [
    ("agent/presentation.py", "format_request", "识别明确要求只调整格式的请求"),
    ("agent/presentation.py", "rehydrate", "重新核对已发布财报、时间范围和引用跨度"),
    ("agent/presentation.py", "transform", "按原句行号排表，重新编号引用"),
]
COMPONENTS["presentation_capture"] = [
    ("agent/presentation.py", "capture_presentation", "保存有引用的原句及其财报发布签名"),
]
COMPONENTS["segment_margin_reuse"] = [
    ("agent/conversation.py", "ExistingTurnExecutor._reuse_financial_evidence", "核对前轮引用并决定是否复用"),
    ("agent/segment_followup.py", "prior_operating_margin", "绑定同一分部、利润口径和对应财年"),
    ("answering/segment_margin.py", "verified_segment_margin", "按同表原文和 Decimal 计算百分点变化"),
]
COMPONENTS["consolidated_statement_reuse"] = [
    ("agent/conversation.py", "ExistingTurnExecutor._reuse_financial_evidence", "复核上一轮引用与本轮范围"),
    ("answering/statement_lookup.py", "lookup_consolidated_line", "验证合并报表标题并取同财年列和来源行"),
]
COMPONENTS["restated_comparison_reuse"] = [
    ("agent/comparison_reuse.py", "comparable_answer", "核对已确认的分部、基准与财年差额"),
    ("agent/comparison_memory.py", "comparison_after_turn", "持久化比较定义和可回查的源坐标"),
    ("agent/presentation.py", "rehydrate_citations", "重新校验财报版本、截止日和引用位置"),
]
COMPONENTS["filing_period_metadata"] = [
    ("agent/filing_period.py", "in_scope_filings", "区分报告财年和披露截止日，核对是否有唯一报告范围"),
    ("agent/filing_period.py", "period_end_answer", "使用目录日期作答，核对可复用的原文引用"),
]
COMPONENTS["market_share_boundary"] = [
    ("agent/market_share.py", "market_share_boundary", "核对上轮公司、财年、报表口径和引用"),
    ("agent/market_share.py", "render_boundary", "说明已披露收入合计能支持的比较范围"),
]
COMPONENTS["pinned_business_table"] = [
    ("agent/pinned_business_table.py", "reuse_pinned_business_table", "复核先前引用表的指标、业务行和财年列"),
    ("agent/pinned_business_table.py", "render_amount", "从同一张年报表返回金额与引用"),
]
COMPONENTS["consolidated_statement_followup"] = [
    ("agent/consolidated_followup.py", "statement_followup", "绑定同一财报后读取正式公司合并报表"),
    ("answering/statement_lookup.py", "titled_statement_values", "核对报表标题、财年列及金额单位"),
    ("agent/consolidated_followup.py", "rescale_generation", "换算数量级并保持原币种"),
]
COMPONENTS["published_segment"] = [
    ("agent/published_segment.py", "first_sales", "按已发布分部标签绑定年报及同表金额"),
    ("agent/published_segment.py", "follow_segment", "复用分部利润率与披露边界"),
    ("answering/segment_margin.py", "verified_segment_margin", "从同一分部核算经营利润率"),
]
COMPONENTS["segment_margin_attribution"] = [
    ("agent/segment_attribution.py", "follow_attribution", "复核同一分部利润率、财年和已公开的来源"),
    ("agent/segment_attribution.py", "select_narratives", "查找管理层解释、收入驱动及分部定义"),
    ("retrieval/store.py", "LiveStore.source_segment_narratives", "在同一份发布财报内查找分部叙述原文"),
]
COMPONENTS["customer_disclosure"] = [
    ("agent/customer_disclosure.py", "customer_end_use", "将客户限定在上一轮的报告主体与同一财年"),
    ("agent/customer_disclosure.py", "source_disclosures", "区分直接采购、间接采购与最终用途"),
    ("retrieval/store.py", "LiveStore.source_customer_disclosures", "读取同一份年报的客户集中度披露"),
]
COMPONENTS["inventory_quarter_boundary"] = [
    ("agent/inventory_followup.py", "inventory_quarter_boundary", "复核年度来源并说明无法定位季度拐点"),
    ("answering/inventory_days.py", "inventory_days", "校验接续日期、合并报表口径和营业成本"),
]
COMPONENTS["inventory_valuation_bridge"] = [
    ("agent/inventory_followup.py", "inventory_bridge_followup", "沿用财年与合并口径，核对同一报告的财务来源"),
    ("answering/inventory_bridge.py", "calculate_bridge", "按净影响、毛利与原表单位计算残差"),
]
COMPONENTS["cash_flow_basis"] = [
    ("agent/cash_flow_followup.py", "cash_flow_followup", "保留逐行核对的自由现金流计算口径"),
    ("answering/cash_flow.py", "cash_flow_rows", "核对合并现金流、固定资产支出和终止经营"),
    ("retrieval/store.py", "LiveStore.source_statement_blocks", "有界读取财报原表及标题"),
]

NODE_COMPONENTS = {
    "catalog": ("catalog", "catalog_snapshot"),
    "plan": ("plan", "query_plan"),
    "regroup": ("regroup_plan", "evidence_regroup"),
    "retrieve": ("retrieve", "retrieve"),
    "fusion": ("fuse", "fusion"),
    "context": ("context", "context_build"),
    "evidence_gate": ("evidence_gate", None),
    "calculate": ("calculate", None),
    "answer": ("answer", "generation"),
    "validate": ("validate", None),
}
for _node, (_function, _stage) in NODE_COMPONENTS.items():
    COMPONENTS["node_" + _node] = [
        ("agent/nodes.py", _function, "实际图节点适配器"),
        ("agent/graph.py", "build_graph", "图结构与条件边"),
        *COMPONENTS.get(_stage, []),
    ]


def code_view(component):
    if component not in COMPONENTS:
        raise HTTPException(404, "component_not_found")
    references = list(COMPONENTS[component])
    if component in {"catalog_snapshot", "query_plan", "evidence_regroup", "fusion", "generation"}:
        references.append(
            (
                "agent/nodes.py",
                {
                    "catalog_snapshot": "catalog",
                    "query_plan": "plan",
                    "evidence_regroup": "regroup_plan",
                    "fusion": "fuse",
                    "generation": "answer",
                }[component],
                "节点适配：调用该实现",
            )
        )
    snippets = []
    for relative, symbol, role in references:
        path = SOURCE_ROOT / relative
        if path.is_symlink() or not path.resolve().is_relative_to(SOURCE_ROOT):
            raise HTTPException(404, "source_unavailable")
        content = path.read_bytes()
        node = ast.parse(content)
        for part in symbol.split("."):
            node = next(n for n in node.body if getattr(n, "name", None) == part)
        lines = content.decode().splitlines()
        end = min(node.end_lineno, node.lineno + 139)
        snippets.append(
            {
                "path": f"src/finrag/{relative}",
                "symbol": symbol,
                "role": role,
                "start_line": node.lineno,
                "end_line": end,
                "sha256": hashlib.sha256(content).hexdigest(),
                "text": "\n".join(lines[node.lineno - 1 : end]),
                "truncated": end < node.end_lineno,
            }
        )
    return {"component": component, "version": "current_checkout", "snippets": snippets}


def component_map():
    return {
        "version": "current_checkout",
        "components": {
            component: [
                {k: v for k, v in s.items() if k not in {"text", "truncated"}}
                for s in code_view(component)["snippets"]
            ]
            for component in COMPONENTS
        },
    }
