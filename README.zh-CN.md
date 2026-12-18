# Financial Report RAG · 美股年报研究

[English](README.md) · [架构与源码](docs/architecture.md) · [架构演进与实验取舍](docs/architecture-decisions.zh-CN.md) · [评测报告](docs/evaluation.md) · [入库指南](docs/data-and-ingestion.md)

用自然语言查年报、核算财务指标，并在同一会话里追问。比如“AMD FY2025 合并营收是多少？管理层如何解释变化？”系统从财务事实表取数，从年报原文找原因，分别展示来源和处理过程。

评测语料覆盖 NVIDIA、AMD、美光、Alphabet 和亚马逊，包括 15 份 10-K 和 1 份修订文件，共 4,961 个检索块、528 项可追溯的年度财务事实。系统只使用已入库的资料，无法提供实时股价或推断未披露的市占率。

## 一轮对话如何执行

默认会话采用 LangGraph 编排的 **Supervisor D**，由 Supervisor 规划任务并直接根据原文证据写答。两个 Worker 分别把结果交还 Supervisor。相互独立的任务可以并行。如果用户问“哪家公司增长更快，为什么”，Supervisor 会先核对计算结果，再让 Research 针对选定公司取证。

```mermaid
flowchart TD
  U["提问和会话历史"] --> S["Supervisor · 解析范围并分派任务"]
  S -->|查数或计算| D["Data · 校验输入并计算"]
  S -->|查披露| R["Research · 检索并精排原文"]
  S -->|范围不明或超出支持范围| L["澄清或说明限制"]
  D --> V["Supervisor · 核对结果"]
  V -->|解释依赖计算结果| R
  R -->|原文及出处| V
  V -->|有依据的解释| W["Supervisor · 根据证据写答"]
  W --> C["核对陈述、范围及引用"]
  C --> F["交付可核验的内容并注明缺项"]
  V -->|纯数值或证据不足| F
  F --> P[("PostgreSQL · 提交本轮记录")]
  L --> P
```

| 模块 | 职责 |
| --- | --- |
| [会话](src/finrag/serving/conversation_api.py) | 读取最近两轮已提交的记录与已确认的历史引用。区分分析财年和资料公开截止日。 |
| [规划](src/finrag/financial/staged.py) | 确认公司、年报版本和要交付的内容，校验范围，按需求分派任务。 |
| [Data](src/finrag/financial/tools.py) | 用结构化参数查询 PostgreSQL 财务事实表，核对单位、期间并执行公式。模型不生成 SQL。 |
| [Research](src/finrag/agent/graph.py) | 用 Voyage 和 pgvector HNSW 检索，最多对 80 个候选做模型精排。在 8,000 token 预算内返回原文、出处和检索范围，省去草稿生成。 |
| [Supervisor](src/finrag/financial/workflow.py) | 核对来源，根据证据[撰写解释](src/finrag/financial/synthesis.py)。混合题可修复一次。解释仍未通过校验时，保留已验证的数字并说明缺项。纯数值查询直接返回结果。 |

图中没有独立 Join 节点。Trace 中的 `financial_join` 表示 Supervisor 内部的交付检查。独立 Critic 仅保留为实验选项。

## 最新评测 · 2026 年 12 月

### 从规则汇总到 Supervisor 统一写答

“AMD 的营收增长了多少？管理层如何解释增长？”这类混合题既要算数字，也要查披露。Data 负责核算，四个版本主要探索如何把数字和年报中的解释组织成一份回答。

| 版本 | 如何生成答案 | 实验结果与取舍 |
| --- | --- | --- |
| A · 规则汇总 | 代码按固定规则合并 Data 的计算结果和 Research 的回答。 | 开发集的 12 道混合题中，10 道严格通过。 |
| B · Research 先写草稿 | Research 先写带引用的草稿，Supervisor 再结合已核验的数字撰写解释。 | 严格通过 12/12，完整性从 88.33 提升到 96.67，代价是同一段解释要写两遍。 |
| C · 草稿加 Critic 复核 | 在 B 的基础上，增加独立模型检查两个 Worker 的输出，向 Supervisor 提出修改建议。 | 同样通过 12/12。Critic 额外消耗 70,528 个 Token，12 次都建议保留原稿，因此默认关闭。 |
| **D · Research 只交证据（默认）** | Research 返回原文和出处，Supervisor 结合 Data 的结果统一写答，再逐条校验。 | 省去中间草稿后，下方端到端对照中混合题的 Token 用量下降了 41%。 |

[12 道混合题的写答实验](docs/evaluation.md#fixed-input-development-comparison)复用了 A 的历史结果，B 和 C 使用相同的对话历史和 Worker 输出。[架构演进与实验取舍](docs/architecture-decisions.zh-CN.md)记录了从检索、记忆到任务分派的决策过程，也可直接查看[四种写答方案的详细对照](docs/architecture-decisions.zh-CN.md#writer)。

### 端到端对照 · 先写草稿还是直接用证据

B 和 D 使用同一版代码、GPT-5.6 Terra 和 Voyage，在各自独立的会话中分别跑完 40 轮开发集和 17 轮已看过的历史回归。**17 道混合题中，两组均有 16 道严格通过。** D 在全部 17 道题上都少用了 Token，其中 16 道更快。

五维分数只统计已交付的回答，含部分回答，满分 100。交付率以可答题为分母。6 道边界题两组都处理正确，计入严格通过。

| 数据集 · 架构 | 交付 | 完整性 | 真实性 | 证据忠实度 | 相关性 | 清晰度 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 开发 · B · 草稿 | 36/36 | 96.67 | 99.44 | 99.44 | 89.44 | 90.00 |
| 开发 · **D · 原文证据** | 36/36 | 98.89 | 98.89 | 98.89 | 90.00 | 92.78 |
| 回归 · B · 草稿 | 13/15 | 90.77 | 98.46 | 98.46 | 89.23 | 87.69 |
| 回归 · **D · 原文证据** | 12/15 | 95.00 | 98.33 | 98.33 | 81.67 | 88.33 |

| 架构 | 严格通过 | 整段通过 | 数值检查 | 调用次数 | Token | p50 / p95（秒） | 费用 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| B · 草稿 | 51/57 | 17/23 | 43/49 | 179 | 820,351 | 8.36 / 13.71 | $1.9052 |
| **D · 原文证据** | 52/57 | 18/23 | 42/49 | 159 | 617,834 | 7.86 / 10.50 | $1.4802 |

D 总计节省 24.7% 的 Token 和 22.3% 的费用。历史回归中两组均严格通过 13/17，D 少交付一题。只看双方都交付的 12 题，完整性同为 95，相关性从 B 的 88.33 降到 D 的 81.67。原留出集已用于分析，本轮无法证明 D 泛化更好。

[评测方法、局限与历史结果](docs/evaluation.md) · [逐轮匿名数据](reports/public/supervisor-bd-57.csv) · [评分细则](specs/009-answer-evaluation/contracts/whole_answer_rubric.json)

## 启动本地 Demo

准备 Python 3.12 和安装了 pgvector 的 PostgreSQL 数据库。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.lock
cp -n .env.example .env
```

在 `.env` 中配置 `DATABASE_URL`、`SEC_USER_AGENT`、`VOYAGE_API_KEY` 和 `OPENAI_API_KEY`。默认模型需要 `gpt-5.6-terra` 访问权限。先按[入库指南](docs/data-and-ingestion.md)下载并发布年报、创建 HNSW 索引。新建文档向量可能计费。语料就绪后运行以下命令。

```bash
fr-rag-serve financial-backfill
fr-rag-serve conversation-db --live --action setup
fr-rag-serve serve
```

打开[研究工作台](http://127.0.0.1:8000/)，通过[就绪检查](http://127.0.0.1:8000/readyz)查看依赖状态。示例按钮只填入问题。发送后，系统可能将检索查询交给 Voyage，将相关历史、财报摘录及计算结果交给 OpenAI。点击步骤可看耗时、输入输出、State 和源码。页面没有用户鉴权，仅供本机使用。

- 浏览器**每轮上限 $0.15**，另有累计停止线。上述回归允许每轮最多预留 $1.50，复杂问题在 Demo 中可能提前停止。
- 默认使用 D。复查 B 可运行 `fr-rag-serve serve --financial-workflow direct`。
- 免费离线演示使用独立会话表。运行 `fr-rag-serve conversation-db --action setup`，再运行 `fr-rag-serve serve --conversation-mock`，使用合成场景。
- `serve --single` 打开旧版单轮 Research 页面。[运行模式与接口](docs/trace-explorer.md) · [目录、脚本与数据流](docs/repository-layout.md)

## 开发与数据说明

离线检查使用 `python -m pytest -q`、`ruff check src tests` 和 `python scripts/verify_public_evidence.py`。暂存后运行 `python scripts/check_publication.py`。[开发指南](docs/development.md) · [规格](specs/) · [公开评测数据](reports/public/README.md)

运行输入与评测标签分离。修改行为时补充回归测试，保留来源、单位、日期和冻结的评测条件。密钥、原始 Trace 和缓存仅保存在本地。

数据来自 SEC EDGAR，来源清单记录原文链接与校验值。公司披露及第三方资料各自保留原有权利。历史版本保留已移除的 PageIndex 辅助代码的来源和许可说明。本项目尚未选定统一开源许可证。
