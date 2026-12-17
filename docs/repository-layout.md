# 目录、模块和数据流

默认入口是 `fr-rag-serve serve`。[启动参数](../src/finrag/serving/cli.py)将 [会话适配器](../src/finrag/serving/conversation_api.py)接入 [Supervisor D](../src/finrag/financial/workflow.py)。入口按需调用 [Data 工具](../src/finrag/financial/tools.py)和 [Research 图](../src/finrag/agent/graph.py)。[完整架构图](../README.zh-CN.md)涵盖两类任务和提前结束分支。下文的 10 个节点描述 Research 内部执行过程。

## 文件职责

| 目录 | 文件 | 职责 |
| --- | --- | --- |
| `agent/` | `runner.py` | 建立一次请求、绑定 policy、调用图，转回原 API/trace 格式 |
| | `graph.py` | 编译 StateGraph；固定边、条件路由、节点记录及统一错误终止 |
| | `nodes.py` | 全部10个图节点的函数适配（含可选regroup/calculate） |
| | `state.py` | `RunState`、`RunContext`、工具回执与终态枚举 |
| | `policy.py` | 统一节点/模型/provider/SQL次数、修复和恢复次数、取消与剩余deadline；金额经唯一账本限制 |
| | `planner.py` | Request / QueryPlan 契约、catalog、prompt、缓存、一次修复及计划校验 |
| | `scope.py` / `scope_gate.py` | 解析原问里的财年和排除条件；在目录读取前处理少量明确无关请求 |
| | `regroup.py` | 可选证据目标重组，默认关闭 |
| | `reference.py` | 迁移期顺序流程对照；默认CLI/API不执行，不是自动故障回退 |
| `financial/` | `workflow.py` | Supervisor 的规划、任务依赖、派发、回执检查与汇合 |
| | `supervisor_skill.py` | 模型规划指令、Data/Research 交付协议和缺项复核 |
| | `data_agent.py` / `tools.py` | 从批准的候选选择工具；用 Decimal 核对和计算 |
| | `store.py` / `facts.py` | 解析来源锚点，支持限定财报范围的 PostgreSQL 读取 |
| | `inventory_turnover.py` | 从已发布报表核对期间、库存和营业成本，计算库存周转天数 |
| | `explanation.py` | 约束 Research 的解释任务和资料来源，审核回执中的引用与已交付金额 |
| `ingestion/` | `acquire.py` | SEC pinned manifest 下载及校验 |
| | `parse.py` | HTML → 文字/表格 block、DOM locator、规范字符区间 |
| | `chunk.py` | block → chunk、source spans、token proxy、稳定配置 ID |
| | `publish.py` | 原文身份/覆盖率预检、缓存 embedding、调用原子发布 |
| | `generalization.py` | 新公司 manifest 的 download / prepare / publish |
| `retrieval/` | `store.py` | PostgreSQL 表、catalog、原子发布、ANN/词法 SQL、过滤与受限超时恢复 |
| | `search.py` | QueryPlan → 搜索任务，query embedding、分组搜索、RRF 候选合并 |
| | `fusion.py` | 通用任务/分组交错；实际 RRF 实现在 `search.py:rank_records` |
| | `selection.py` | Top80 后选择 reranker，并串起 rerank 与 context 两个 trace 阶段 |
| | `rerank.py` | LLM 批次评分、来源行号、缓存与校验 |
| | `evidence.py` | 精排输入整理、原文去重/展开及最终证据选择 |
| | `context.py` | EvidenceStore、span 合并、表格/来源文本构建 |
| | `need_context.py` | 可选按 need 分配上下文的策略，默认配置未启用 |
| | `lexical.py` | BM25 postings/statistics 和同预算替换查询 |
| `answering/` | `generation.py` | 原问＋计划＋证据 → 回答；格式、need、引用 ID 校验及一次结构修复 |
| | `calculations.py` | 可选来源锚点＋有界 Decimal 表达式；默认关闭，尚非财务口径验证工具 |
| `providers/` | `llm.py` | DeepSeek、PaidClient、持久预留/结算账本、query embedding 基类 |
| | `embedding.py` | Voyage 缓存、批次与向量校验基础实现 |
| | `voyage.py` | 共用账本的 document/query embedding 和可选专用 CrossEncoder |
| | `traced.py` | 模型调用 span、请求级调用次数检查 |
| `core/` | `models.py` | Filing、Block、Chunk、Hit 及离线证据标签模型 |
| | `config.py` | 项目根目录与本地设置；密钥只从忽略的配置/环境读取 |
| | `files.py` | JSON/JSONL、hash、原子写文件 |
| | `tracing.py` | span、嵌套关系、时间与实际源码身份 |
| | `deadlines.py` | 旧串行实验信号超时工具；当前CLI/API/评测均使用RunControl，未接入此适配 |
| `serving/` | `cli.py` / `api.py` | 可信本地命令与 HTTP/SSE 入口 |
| | `admission.py` | 同机 HTTP 进程共享执行名额，按请求类型和会话归属区分取消信号 |
| | `publication_audit.py` / `readiness.py` | 发布前只读核对年报、索引与财务事实，运行期间检查依赖与预算 |
| | `runtime.py` | 在资源初始化前建立trace/control，调用agent、清理资源、记录图外失败与总耗时 |
| | `resources.py` / `config.py` | 创建每次请求的依赖、读取默认配置与共享账本 |
| | `errors.py` | 存储/provider 可公开的错误代码类型 |
| | `explorer.py` / `code_view.py` | 安全 trace 投影、固定代码白名单和当前行号 |
| | `history.py` | 可信run/case目录、成员校验、有界只读历史回放 |
| | `static/js/` / `static/css/` | 按transport/state/workflow/inspector/results拆分，无需npm构建；详见[UI文件职责](trace-explorer.md) |
| `evaluation/` | `__main__.py` | 一个入口：check-data / build-intents / run / prepare-judge / export-judge / score |
| | `run.py` | 只接收query-only数据，通过serving.query运行；支持同账本批次限额与身份绑定续跑，可能收费 |
| | `answers.py` | 保存回答的事实/数字/引用逐项评分及审核材料 |
| | `rubric.py` | 五维 Judge prompt 和导入判定的评分；不自动调用模型 |
| | `evidence.py` | 精确来源 span 的证据组 recall，无旧实验依赖 |
| | `dataset.py` | 采纳后小集的schema、哈希、来源区间和family校验，不调用DB/API |
| | `benchmark.py` | 保存Trace的阶段覆盖/范围检查、导入行为判定、复用答案评分与成对报告，不自动Judge |
| 包根 | `cli.py` / `models.py` | 两个薄兼容入口，分别供已安装 CLI 和冻结数据构建器使用 |

## LangGraph：节点、边与模块怎么串起来

核对日期：2026-11-12。**不是都写在`runner.py`里**。运行入口、图结构、节点适配和算法分四层；`agent/`中的文件不是多个Agent。

| 层次 / 文件 | 负责什么 | 不负责什么 |
|---|---|---|
| `serving/runtime.py:query` | 在资源初始化前创建trace/control，打开DB/provider依赖，调用runner、清理并保存trace | 不定义业务节点顺序 |
| `agent/runner.py:execute` | 组装RunContext，绑定共享控制，调用`build_graph().invoke(...)`，统一返回/失败/证据兜底 | 不逐段手写检索或精排算法，也不定义图的边 |
| `agent/graph.py:build_graph` | 注册10个节点、定义边和条件路由；`wrap`记录节点执行并统一处理异常 | 不承载SQL、打分或生成prompt |
| `agent/nodes.py` | 每个node的输入输出适配，调用已有planner/retrieval/answering模块，写业务状态与trace | 不另建一套检索算法 |
| `agent/state.py` | `RunState`单轮业务数据、`RunContext`活依赖、`Outcome`终态；另有会话/回合/范围/证据引用持久化契约 | 不把客户端、候选或费用控制器存入 checkpoint |
| `agent/policy.py` | 全请求节点/模型/provider/SQL次数、deadline、取消和金额预留协作 | 不定义下一节点；唯一持久金额账本仍由`providers/llm.py`管理 |

当前是**有planner的有界workflow**：图结构由代码预先定义，LLM决定取证需求、查询文本和限定范围。不是让LLM每轮任意选择工具的ReAct，也不是多Agent；`Plan.tasks`是检索任务参数，不会动态生成新的LangGraph节点。

### Research 执行路径

```mermaid
flowchart TB
    input["CLI / API"] --> runtime["serving/runtime.py: query"]
    runtime --> runner["agent/runner.py: execute"]
    runner --> catalog["catalog：资料目录"]
    catalog --> plan["plan：改写/拆解与范围校验"]
    plan --> route{"action / 配置"}
    route -->|"clarify / insufficient / error"| done["END → runner收尾 → runtime保存trace"]
    route -->|"retrieve；默认"| retrieve["retrieve：查询向量 + 分组SQL检索"]
    route -.->|"regroup=true"| regroup["regroup：证据目标重组"]
    regroup -.-> retrieve
    retrieve --> fusion["fusion：RRF + task/company-FY交错"]
    fusion --> context["context：Top80精排 + 证据pack"]
    context --> gate{"evidence_gate"}
    gate -->|"空证据 / retrieve-only"| done
    gate -->|"有证据；默认"| answer["answer：生成回答"]
    gate -.->|"calculation_tool=true"| calculate["calculate：可选Decimal计算"]
    calculate -.-> answer
    answer --> validate["validate：终态归类"]
    validate --> done
```

图中省略了各阶段失败后的 `END` 边，虚线表示默认关闭的路径。查看当前编译图可运行：

```bash
python -c 'from finrag.agent.graph import build_graph; print(build_graph().get_graph().draw_mermaid())'
```

### 全部10个注册节点

| 节点 | 输入 → 写入RunState | 实际实现 / 与其他模块的调用 |
|---|---|---|
| `catalog` | 请求与披露截止日 → 目录快照或范围终态 | `nodes.catalog` 先检查明确无关请求，再用 `LiveStore.catalog` 读取已发布财报与别名 |
| `plan` | 原问、目录及可选会话历史 → `original_plan`、`plan` 或终态 | `nodes.plan` 调用单轮 planner 或会话 planner，生成检索任务并校验 |
| `regroup`（默认关） | plan → 重组后的`plan` | `nodes.regroup_plan → agent/regroup.py:regroup`；保留需求/公司/期间，限制SQL预算，不是再补查一轮 |
| `retrieve` | plan → `records`（每job的query、公司/财年、hits） | `nodes.retrieve → PlannedRetriever.search → prepare_searches → Voyage query embedding → LiveStore.search`；真实HNSW/可选lexical SQL |
| `fusion` | records → `ranked`（≤512候选） | `nodes.fuse → retrieval/search.py:rank_records`；RRF及group/task交错去重；默认只融多路dense结果，不等于hybrid |
| `context` | ranked＋plan → `selected`、`evidence`、`context_metadata` | `nodes.context → selection.select_context`：取Top80→`rerank.grade_candidates`→`evidence.select_reranked`；一次node内完成精排、表格/原文组装和预算裁剪 |
| `evidence_gate` | evidence → `evidence_status`、`outcome` | `nodes.evidence_gate`只判断有无证据；`available_unverified`不表示足以正确回答 |
| `calculate`（默认关） | 实际来源/操作数 → `calculation_results` | `nodes.calculate → answering/calculations.py:prepare_calculations`，模型取操作数、受限Decimal执行；不是任意Python |
| `answer` | 原问＋plan＋evidence（可选计算）→ `generation` | `nodes.answer → answering/generation.py:generate_answer`；包含既有结构/引用ID检查及有限格式修复 |
| `validate` | structured_answer.sections → `outcome` | `nodes.validate`：所有section为supported则answered，否则partial_answer；**没有独立语义Judge或财务正确性验证** |

默认完整问题走8个节点；10是包含两条可选路径的注册数量，16是单请求允许的节点执行上限。node不是一次API调用：`retrieve`内有embedding和多次SQL，`context`内有多个rerank批次，schema修复也可能增加模型调用。

### 全部边与分支条件

| 来源 | 正常下一步 | 提前结束 / 其他条件 |
|---|---|---|
| `START` | `catalog` | — |
| `catalog` | `plan` | 明确无关的独立请求或错误 → END |
| `plan` | `retrieve` | error或action不是retrieve → END；否则regroup=true → regroup |
| `regroup` | `retrieve` | error → END |
| `retrieve` | `fusion` | error → END |
| `fusion` | `context` | error → END |
| `context` | `evidence_gate` | error → END |
| `evidence_gate` | `answer` | error、无证据或do_generate=false → END；其余calculation_tool=true → calculate |
| `calculate` | `answer` | error → END |
| `answer` | `validate` | error → END |
| `validate` | `END` | 最终清理由runner/runtime完成 |

路由函数是`graph.py:after_plan`和`after_gate`；其他错误分支在`build_graph`内定义。图没有回到retrieve的环，没有自动上网补查，也没有LangGraph重试策略。有限schema修复/SQL超时恢复在具体工具内部且受policy计数，不是图循环。澄清目前终止本次请求，不是持久暂停；调用方补充`confirmed_context`后发起新请求。

### 跟着一次请求读代码

```text
serving.cli / serving.api
  → serving.runtime.query                   接入、资源、保存trace
  → agent.runner.execute                    绑定RunContext/RunControl
  → agent.graph.build_graph().invoke(...)    依据边推进
  → agent.nodes.<node>                      适配业务状态
       plan    → agent.planner / scope
       retrieve→ retrieval.search → providers.voyage / retrieval.store
       fusion  → retrieval.search.rank_records
       context → retrieval.selection → retrieval.rerank / evidence / context
       answer  → answering.generation → providers.llm
  → runner.finish / release_unused → runtime返回
```

`RunState` 传递请求、计划、候选、证据和回答。`RunContext` 持有连接、模型客户端与预算控制。Trace 记录各节点的状态变化和阶段输入输出。会话历史和 checkpoint 由外层会话入口管理。`reference.py` 保留顺序执行对照。

想改**顺序/分支**看graph；改**检索/精排算法**看retrieval；改**规划/生成prompt**看planner/generation；改**预算/取消**看policy及provider账本。仅查看代码不需要触发付费请求。

## 入库如何连接查询

`acquire → parse → chunk → publish.ingest_html → Voyage embedding → LiveStore.publish`。发布事务同时写入 documents、blocks、chunks、publications、postings、term_stats 和 index statistics。查询从 catalog / chunks / blocks 读取，不在每个问题中重新解析 HTML。新财报继续用 `scripts/ingest_manifest.py` 或 CLI `ingest`。

只保留 `finrag_live_ready`：16 份财报、4,961 个 chunk、一个切块配置。前一轮删除两套旧 schema 释放约 593 MiB，历史报告压缩净减约 1 GiB；[清理回执](../reports/public/cleanup.json)为历史记录。本轮没有重新入库或改写向量。

## 状态、预算和环境

- `RunState` 是单次运行的业务状态；live client / 连接不进入状态，放在请求独立的 `RunContext`。
- 图默认最多 16 次节点执行、32 次模型调用；原有 ≤192 SQL 尝试、Top80、8K / 24K 和累计计费停止线不变。金额预留与结算仍只有原 ledger 一套，新增 run/operation 归属。
- 当前默认deadline为180s，单请求上限$0.15，其中$0.04为答案headroom；在节点和外部调用前后检查。deadline为协作式，HTTP阶段/SQL timeout受剩余时间约束，不承诺立即强行中断所有在途操作。
- 持久 checkpoint 和会话记忆属于外层多轮入口。`available_unverified` 表示已找到待核实的证据。
- 使用 Python 3.12。运行与开发依赖见 `requirements.lock`，完整评测环境见 `requirements-evaluation.lock`。

[图定义](../src/finrag/agent/graph.py) · [迁移与执行策略](rag-agent-refactor.md)

图执行显式关闭 LangSmith 自动上报，继续使用本地 trace；没有新接入云端观测账户。

## 当前保留的脚本

`README.zh-CN.md` 的“scripts 里每个文件是什么”列出全部六个脚本、输入输出、命令和费用。它们是两个仍在用的数据配方、manifest 入库、只读 SQL 检查、暂存区安全扫描和公开结果校验。旧实验驱动、synthetic benchmark、vendor 树检索、prompts 和整个 archive 已删除；当前运行和测试不依赖它们。

2026-11-12：Workflow Explorer直接使用实际图定义；每个新node记录白名单State前后变化，node与stage事件分别投影。旧trace仅展示当时记录，不重建历史。目录整理保留现有Python业务分层，删除被模块化前端替换的旧app.js/style.css，无新增archive。

## 多轮会话入口

| 文件 | 入口与调用关系 |
| --- | --- |
| `agent/conversation.py` | `ConversationCoordinator.submit` → DB 受理 → ConversationGraph（prepare / execute_turn）→ DB 原子完成；MemoryView/Resolution/RetrievalDecision 为可替换策略契约。`ExistingTurnExecutor` 调用 runner，并共享同一个 Trace/RunControl |
| `agent/runner.py`、`agent/nodes.py` | 内部可信调用可传 prepared_plan；catalog 后再次校验，跳过重复 planner。`finalize=False` 将终态交给会话层；旧单轮入口保持原行为 |
| `serving/conversations.py` | `ConversationRepository`：显式 setup/inspect、create/get/history、admit/complete、operator interrupt；相同请求不重复执行、CAS 版本与进行中约束、未知费用阻断 |
| [`serving/conversation_audit.py`](../src/finrag/serving/conversation_audit.py) | [会话恢复校验](development.md#verify-restored-conversations)通过已提交的回执核对状态、引用来源和快照摘要，不执行模型 |
| `agent/state.py` | 区分 durable Conversation/ConversationTurn/EvidenceRef 与 ephemeral RunState/RunContext；显式 ScopePatch 支持设置和清空，保留来源回合 |
| `tests/test_conversation_state.py` | 无数据库：契约、范围 patch、可信计划交接与原校验复用 |
| `tests/test_conversation_repository.py` | 显式开启的真实临时 PostgreSQL：重启/隔离/并发/防重/回滚/故障测试；无模型 HTTP |

`serve --conversation-live` 在本机启用真实问答，先读最近两轮已提交记录，再复用共享问答图，并将结果写入 `finrag_conversations_live`。`serve --conversation-mock` 使用独立的 `finrag_conversations`。启动命令和预算见 [README](../README.zh-CN.md#多轮会话基础设施f0f7)。

F4–F6 增量：`agent/conversation_evidence.py` 处理引用校验/缺项/合并契约，`agent/conversation_mock.py` 提供声明的合成资料与离线策略，`serving/conversation_api.py` 注册会话端点及私有 trace 存取。前端入口为 `static/conversation.html` 与 `js/conversation.js`，通过共享 `transport.js` 接收真实 SSE 阶段事件；`css/conversation.css` 复用原视觉样式。API 创建/列表/历史/回合/取消分别对应 Repository 的 create/list/history/turn，执行通过 coordinator.submit。测试入口是 `tests/test_conversation_api.py`（临时 PostgreSQL 与 HTTP）和 `tests/test_conversation_evidence.py`（纯离线源文/合并契约）。

### F7 多轮实验入口

- `evaluation/conversation_fixtures.py`：类型化的可见输入、当前环境回执、summary/cache 探针及离线端口；不接收 expected 标签或未来回合。
- `evaluation/conversations.py`：按序执行、逐轮与逐会话分母、判定、资源事件、私有 trace/报告和脱敏聚合回执。入口：`python -m finrag.evaluation conversations --output reports/current/conversation_foundation_example`。
- `data/evaluation/conversation_foundation/`：合成基础设施场景及字段说明；不是真实财报 Golden 数据。
- `tests/test_conversation_evaluation.py`：缺失/重复结果、标签隔离、摘要锚点、费用守卫、故障及报告回归；PostgreSQL 项需显式开启集成开关。

该入口只使用自身新建并清理的临时 schema，不修改演示页面的会话或财报库；报告路径与运行方法见 [评测说明](evaluation.md#conversation-foundation-contracts-f7)。
