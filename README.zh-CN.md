# Financial Report RAG · 美股年报研究

[English](README.md) · [架构与源码](docs/architecture.md) · [评测报告](docs/evaluation.md) · [入库指南](docs/data-and-ingestion.md)

用自然语言查年报、核算财务指标，并在同一会话里追问。比如“AMD FY2025 合并营收是多少？管理层如何解释变化？”系统从财务事实表取数，从年报原文找原因，分别展示来源和处理过程。

评测语料覆盖 NVIDIA、AMD、美光、Alphabet 和亚马逊，包括 15 份 10-K 和 1 份修订文件，共 4,961 个检索块、528 项可追溯的年度财务事实。系统只使用已入库的资料，无法提供实时股价或推断未披露的市占率。

## 一轮对话如何执行

默认会话采用 LangGraph 编排的 **Supervisor B**。Supervisor 负责规划和最终作答。两个 Worker 分别把结果交还 Supervisor。相互独立的任务可以并行。如果用户问“哪家公司增长更快，为什么”，Supervisor 会先核对计算结果，再让 Research 针对选定公司取证。

```mermaid
flowchart TD
  U["本轮问题与会话历史"] --> S["Supervisor · 确认范围、拆分任务"]
  S -->|查数或计算| D["Data · 查年报事实表、执行公式"]
  S -->|解释或找披露| R["Research · 检索、精排、引用原文"]
  S -->|范围不清或超出资料库| L["澄清或说明限制"]
  D --> V["Supervisor · 核对返回结果"]
  V -->|解释依赖计算结果| R
  R --> V
  V -->|混合题且证据充分| W["Supervisor · 撰写和核验解释"]
  V -->|单项任务或部分交付| F["Supervisor · 交付答案"]
  W -->|采用新稿或回退到有依据的原稿| F
  F --> P[("PostgreSQL · 保存本轮状态")]
  L --> P
```

| 模块 | 职责 |
| --- | --- |
| [会话](src/finrag/serving/conversation_api.py) | 读取最近两轮已提交的记录与已确认的历史引用。区分分析财年和资料公开截止日。 |
| [规划](src/finrag/financial/staged.py) | 确认公司、年报版本和要交付的内容，校验范围，按需求分派任务。 |
| [Data](src/finrag/financial/tools.py) | 用结构化参数查询 PostgreSQL 财务事实表，核对单位、期间并执行公式。模型不生成 SQL。 |
| [Research](src/finrag/agent/graph.py) | 用 Voyage 和 pgvector HNSW 检索，最多对 80 个候选做模型精排，在 8,000 token 证据预算内组织带引用的回答。 |
| [Supervisor](src/finrag/financial/workflow.py) | 校验来源和回执。符合条件的混合题由 Supervisor [撰写解释](src/finrag/financial/synthesis.py)，保留核算结果。校验失败时沿用有证据支持的原稿。 |

图中没有独立 Join 节点。Trace 中的 `financial_join` 表示 Supervisor 内部的交付检查。独立 Critic 仅保留为实验选项。

## 最新评测 · 2026 年 12 月

**11 段对话，17 轮端到端回归。** A 复用历史结果，B 用新会话重新跑完同一批题。这批题已经看过。两版都交付了 15 个可答回合中的 13 个，另有 2 个证据不足的边界题，两版都正确拒绝推算。前两行只评已交付答案，后两行把未交付的可答题计零，满分 100。

| 版本 · 分母 | 完整性 | 真实性 | 证据忠实度 | 相关性 | 清晰度 |
| --- | ---: | ---: | ---: | ---: | ---: |
| A · 13 | 78.5 | 98.5 | 98.5 | 89.2 | 81.5 |
| **B · 13** | **90.8** | **98.5** | **98.5** | **90.8** | **87.7** |
| A · 15 | 68.0 | 85.3 | 85.3 | 77.3 | 70.7 |
| B · 15 | 78.7 | 85.3 | 85.3 | 78.7 | 76.0 |

| 版本 | 严格通过 | 整段通过 | 混合题通过 | 数值检查 | Token | p50 / p95 | 费用 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A | 10/17 | 4/11 | 2/5 | 13/19 | 175,750 | 7.62 / 14.09 秒 | $0.418 |
| B | 13/17 | 7/11 | 5/5 | 13/19 | 226,512 | 8.61 / 20.56 秒 | $0.537 |

B 提高了混合题的解释完整性，费用和延迟也上升了。固定上游回放后，新增通过的 3 轮中，只有 1 轮能直接归因于最终写答。仍有 2 轮未交付，另有 2 轮只给计算结果，漏列用户要求的原始值。本阶段结项，严格通过率 90% 和整段通过率 80% 两项目标仍未达到。

开发集另有 12 道混合题固定了上游结果。直接写答与增加 Critic 均通过 12/12，Critic 没有要求修改，因此默认关闭。[评测方法、局限与历史 41/49 轮结果](docs/evaluation.md) · [配对分数](reports/public/supervisor-direct-17.json) · [评分细则](specs/009-answer-evaluation/contracts/whole_answer_rubric.json)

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
- 免费离线演示使用独立会话表。运行 `fr-rag-serve conversation-db --action setup`，再运行 `fr-rag-serve serve --conversation-mock`，使用合成场景。
- `serve --single` 打开旧版单轮 Research 页面。[运行模式与接口](docs/trace-explorer.md) · [目录、脚本与数据流](docs/repository-layout.md)

## 开发与数据说明

离线检查使用 `python -m pytest -q`、`ruff check src tests` 和 `python scripts/verify_public_evidence.py`。暂存后运行 `python scripts/check_publication.py`。[开发指南](docs/development.md) · [规格](specs/) · [公开评测数据](reports/public/README.md)

运行输入与评测标签分离。修改行为时补充回归测试，保留来源、单位、日期和冻结的评测条件。密钥、原始 Trace 和缓存仅保存在本地。

数据来自 SEC EDGAR，来源清单记录原文链接与校验值。公司披露及第三方资料各自保留原有权利。历史版本保留已移除的 PageIndex 辅助代码的来源和许可说明。本项目尚未选定统一开源许可证。
