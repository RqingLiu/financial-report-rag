# Evaluation evidence and limits

[Architecture decisions and experiment trade-offs (中文)](architecture-decisions.zh-CN.md) connects these results to the changes in retrieval, planning and answer generation.

## Supervisor D vs B · December 16, 2026

**D is the default for live conversations.** On mixed questions B asks Research for a draft before the Supervisor writes. D passes the original evidence to the Supervisor, which writes and validates the explanation. See the [execution flow](architecture.md) and [anonymous paired rows](../reports/public/supervisor-bd-57.csv).

Each mode started 23 empty sessions on the same application revision, using GPT-5.6 Terra, Voyage, 16 filings, 528 annual facts and a two-turn memory window. Retrieval and reranking limits were fixed. The run order was B development, D development, D regression, B regression. Each group had isolated application caches and up to two concurrent dialogues. Provider caching and model sampling may vary. Each turn used its own session's actual history and ran once. The regression panel is the former holdout, already examined during development.

### Quality and delivery

The [rubric](../specs/009-answer-evaluation/contracts/whole_answer_rubric.json) scores each dimension from 1 to 5, scaled by 20. Assistant review used the original requests, history, references, evidence and visible answers. There was no paid judge or independent blind review. Means below cover delivered answers including partial ones. The delivery denominator excludes six scope controls, all handled correctly by both modes.

| Panel · Mode | Delivered | Completeness | Truthfulness | Faithfulness | Relevance | Clarity |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Dev · B | 36/36 | 96.67 | 99.44 | 99.44 | 89.44 | 90.00 |
| Dev · **D** | 36/36 | 98.89 | 98.89 | 98.89 | 90.00 | 92.78 |
| Regression · B | 13/15 | 90.77 | 98.46 | 98.46 | 89.23 | 87.69 |
| Regression · **D** | 12/15 | 95.00 | 98.33 | 98.33 | 81.67 | 88.33 |

On the 12 regression turns both delivered, completeness tied at 95, truthfulness and faithfulness at 98.33 and clarity at 88.33. Relevance fell from 88.33 to 81.67. Some D answers included unrelated filing details. Counting missing answers as zero across all 15 answerable regression turns reduces completeness to 78.67 for B and 76.00 for D. This sample does not establish a generalization gain.

Strict passes require correct behavior, task delivery, citations and minimum scores. A dialogue passes only if every turn passes. Numeric checks include requested operands missing from the visible answer.

| Panel · Mode | Strict | Dialogues | Numeric | Tokens | p50 / p95 (s) | USD |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Dev · B | 38/40 | 10/12 | 30/30 | 592,510 | 8.38 / 11.49 | 1.3674 |
| Dev · D | 39/40 | 11/12 | 30/30 | 453,111 | 7.87 / 9.34 | 1.0756 |
| Regression · B | 13/17 | 7/11 | 13/19 | 227,841 | 7.80 / 16.05 | 0.5378 |
| Regression · D | 13/17 | 7/11 | 12/19 | 164,723 | 7.14 / 11.67 | 0.4047 |

### Combined resource use

| Mode | Strict passes | Entire dialogues | Numeric checks | Calls | Tokens | p50 / p95 (s) | Cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| B | 51/57 | 17/23 | 43/49 | 179 | 820,351 | 8.36 / 13.71 | $1.9052 |
| **D** | 52/57 | 18/23 | 42/49 | 159 | 617,834 | 7.86 / 10.50 | $1.4802 |

Both passed 16/17 mixed turns. D used fewer tokens on all 17 (284,951 vs 482,626) and finished faster on 16. Overall p95 fell 23.4%. The evaluation allowed reservations up to $1.50 per turn. The demo caps each turn at $0.15. Costs come from the local usage ledger. Latencies are elapsed seconds per turn, with nearest-rank p95. Run `python scripts/verify_public_evidence.py` to recompute the panel summaries.

## Earlier Supervisor B comparison

This earlier study compared A with B and separately evaluated an advisory Critic. [Paired scores](../reports/public/supervisor-direct-17.json) come from a different run.

### End-to-end regression

Eleven dialogues, 17 turns, GPT-5.6 Terra and Voyage, the same 16 filings, 528 annual facts and [five-dimension rubric](../specs/009-answer-evaluation/contracts/whole_answer_rubric.json). A reuses an earlier complete run. B started fresh sessions with isolated caches and actual conversation prefixes. The regression allowed reservations up to $1.50 per turn. The demo retains a lower $0.15 ceiling. Review used the original evidence and numeric checks without a paid judge or independent second reviewer.

| Arm · population | Completeness | Truthfulness | Faithfulness | Relevance | Clarity |
| --- | ---: | ---: | ---: | ---: | ---: |
| A · 13 | 78.5 | 98.5 | 98.5 | 89.2 | 81.5 |
| **B · 13** | **90.8** | **98.5** | **98.5** | **90.8** | **87.7** |
| A · 15 | 68.0 | 85.3 | 85.3 | 77.3 | 70.7 |
| B · 15 | 78.7 | 85.3 | 85.3 | 78.7 | 76.0 |

13 denotes delivered answers. 15 includes both undelivered answerable turns with five zeros. Rows use a per-turn arithmetic mean on a 100-point scale. The two controls require a supported boundary decision and are excluded from answer averages. Both arms passed both controls. A strict pass requires the expected behavior, required content, numeric checks and evidence boundaries, no material error and at least 3/5 on each applicable dimension. A dialogue passes only when every turn passes.

| Arm | Strict | Whole dialogue | Mixed | Visible checks passed | Calls | Tokens | p50 / p95 seconds | USD |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A | 10/17 | 4/11 | 2/5 | 13/19 | 44 | 175,750 | 7.62 / 14.09 | 0.41771964 |
| B | 13/17 | 7/11 | 5/5 | 13/19 | 50 | 226,512 | 8.61 / 20.56 | 0.53654146 |

Every previous strict pass remained a pass. B used 28.9% more tokens. Costs are estimates from the project ledger. The nearest-rank p95 is the slowest observation at this sample size. Run `python scripts/verify_public_evidence.py` to recompute the two arms from 17 paired rows. `wall` is elapsed seconds. The file contains scores and usage only.

**Where the change came from.** Five mixed turns attempted direct writing. Three accepted the new draft, two fell back. A separate local replay removed only the writer and matched all 36 upstream model request hashes. Of the three newly passing turns, one recovered a missing accounting explanation in that step. The other two used the fallback, with better information already present upstream. A and B differed in upstream execution, so the historical comparison cannot isolate the writer.

**Remaining failures.** One year-order disagreement and one cross-filing scope conflict prevented delivery. Two delivered answers omitted the requested inputs to an average or comparison. B computed 18 of 19 required figures internally and displayed 13, all correct. Research-only relevance slipped from 72 to 68. The run falls short of 90% strict turns and 80% complete dialogues. A fresh panel and independent review are still needed for a generalization claim.

### Fixed-input development comparison

The 12 mixed turns are a subset of the 40-turn development cohort. Six schedules were parallel and six serial. Both variants used the same history, worker returns and 119 original context passages. These scores measure the final stage only.

| Arm | Completeness | Truthfulness | Faithfulness | Relevance | Clarity | Strict | Numeric | Fallback |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A · prior | 88.33 | 98.33 | 98.33 | 83.33 | 85.00 | 10/12 | 18/18 | — |
| B · direct | 96.67 | 98.33 | 98.33 | 86.67 | 86.67 | 12/12 | 18/18 | 5/12 |
| C · advisory Critic | 98.33 | 98.33 | 98.33 | 90.00 | 91.67 | 12/12 | 18/18 | 4/12 |

The Critic recommended keeping all 12 drafts. Its calls alone used 70,528 tokens and $0.142736. C scored higher on some dimensions, but no review requested a revision. This small sample cannot distinguish writer variability from a review effect.

---

Earlier experiments below used different panels and arm names. Their configuration descriptions refer to the runs on their respective dates.

[Offline evaluation framework and dataset audit](evaluation-framework.zh-CN.md) · [Development scenarios for review](../data/evaluation/scenario_development/review.zh-CN.md). The new scenarios have source and arithmetic checks only. The historical results below retain their original denominators.

## Supervisor qualification · 2026-12-14

**The candidate did not qualify.** It used fewer tokens and was faster on the independent panel. Two unanswered Data requests cost six numeric checks, and one mixed answer discussed both issuers when only one was requested. The released comparison arm passed one more turn. The local serving default did not change.

[Per-turn measurements](../reports/public/supervisor-qualification.csv) cover seven runs on three overlapping cohorts. Run `python scripts/verify_public_evidence.py` to recompute this table. Each row uses its own conversation history. Compare versions within a cohort. The last two rows reuse 12 unblinded questions from the independent panel. They measure repairs on known examples and cannot reverse the acceptance decision.

| Cohort | Arm | Strict | Numeric | Completeness | Truthfulness | Faithfulness | Relevance | Clarity | Tokens | p50 / p95 (s) | USD |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| development | previous | 55/63 | 20/24 | 96.40 | 98.00 | 98.80 | 87.20 | 87.60 | 1,141,783 | 1.819 / 11.872 | 0.38226290 |
| development | candidate | 60/63 | 24/24 | 96.80 | 97.20 | 97.20 | 89.20 | 88.00 | 1,074,132 | 1.784 / 13.028 | 0.36008808 |
| independent | single | 12/17 | 15/19 | 84.00 | 81.33 | 80.00 | 57.33 | 53.33 | 562,521 | 9.836 / 22.458 | 0.19675470 |
| independent | released | 15/17 | 18/19 | 92.00 | 89.33 | 89.33 | 69.33 | 66.67 | 546,187 | 9.883 / 36.217 | 0.18896982 |
| independent | candidate | 14/17 | 13/19 | 84.00 | 86.67 | 86.67 | 68.00 | 70.67 | 522,402 | 7.900 / 21.335 | 0.17814380 |
| retired | before | 9/12 | 14/14 | 88.89 | 85.00 | 83.33 | 72.22 | 74.44 | 343,041 | 9.524 / 20.775 | 0.11728326 |
| retired | after | 11/12 | 14/14 | 100.00 | 97.78 | 96.11 | 79.44 | 79.44 | 385,452 | 7.798 / 16.946 | 0.13251198 |

- **Denominators.** Strict checks include controls. Quality averages use 50 answerable turns in development, 15 in the independent panel and 11 in the follow-up. Development weights turns equally. The other cohorts weight Data, Research and mixed tasks equally. Numeric checks include missing results. An independent response can pass a numeric check while its explanation fails.
- **Scoring.** The five digits in `grades` follow the column order above and use a 1–5 scale. Controls have blank grades. Missing deliveries score zero in this table. The original independent scorer gave partial credit to one unnecessary clarification in each arm. Its candidate scores were 85.33, 93.33, 93.33, 69.33 and 76.00. Both conventions fail the requirement that every dimension exceed 80. The CSV preserves the original grades. The assistant reviewed the independent answers with arm names hidden. There was no independent human review or paid judge.
- **Conditions.** DeepSeek Flash and Voyage used the same 16 filings and 528 annual facts. Development reports service time. The other cohorts report elapsed time including the client. At 17 turns, nearest-rank p95 is the maximum. Local cost estimates include query embeddings. The independent comparison cost $0.56386832 in total.
- **Interpretation.** The 63-turn candidate improved five strict outcomes in aggregate. Truthfulness and faithfulness fell, and p95 rose. The independent panel reused the corpus with new questions. This tests transfer across tasks within that corpus. The later session and citation fixes have only offline evidence. Production readiness still requires a new qualified build, independent acceptance and checks in the target deployment.

<a id="paired-contract-replay"></a>

## Paired contract replay · 2026-12-13

Two archived runs covered the same 63 turns with DeepSeek Flash and GPT-5.4 mini. The offline replay used the stored model outputs, turn order and evidence. Both versions read all 126 turn records. The comparison includes a second pass without the redundant metric, operation and citation fields. It produced the same post-change decisions and rendered text.

| Check | Before | After |
| --- | ---: | ---: |
| Rebuild and recall a pinned comparison, same dialogue under two providers | 1/2 | 2/2 |
| Supervisor proposals passing plan validation, before tool authorization | 56/65 | 58/65 |
| Authorized Data assignments on eight matched inputs per provider | 9/16 | 13/16 |
| Research planning receipts passing validation, including retries | 16/21 | 18/21 |
| First answer drafts passing structural checks | 47/52 | 49/52 |
| Turns with a valid draft after available repairs | 50/52 | 51/52 |

Data authorization stayed at 8/8 for DeepSeek and moved from 1/8 to 5/8 for GPT. Of the four newly authorized assignments, three yielded all requested figures from local filings. One lacked a qualifying fact for one issuer. A reversed subtraction remained blocked. The 50 previously valid writer outputs were unchanged in the replay. A cross-issuer citation still failed validation.

The cohorts overlap and the denominators differ by component. Frozen drafts cannot measure how models respond to a new prompt, whether a different route improves the final answer, or how much time and money it saves. Historical rubric scores and release status remain unchanged.

### Follow-up checks on the same development data

Replaying the 52 turns with recorded writer calls preserved the 51 accepted outputs. One rejected cross-issuer comparison yielded a partial answer with one visible gap. No new model output was generated in this check.

A separate live diagnostic repeated nine DeepSeek and two GPT turns, matched to each provider's earlier run. It included known failures and controls. The model mix and small, selected sample preclude provider ranking or an acceptance claim.

| Check | Matched historical turns | Live candidate |
| --- | ---: | ---: |
| Strict pass, including three boundary cases | 6/11 | 10/11 |
| Five scores on eight answerable turns, in rubric order | 70 / 75 / 75 / 67.5 / 65 | 100 / 100 / 100 / 87.5 / 85 |
| Labeled numeric checks | 4/4 | 4/4 |
| Provider calls including embeddings | 36 | 31 |
| Language model tokens | 332,074 | 302,055 |
| Service median / nearest-rank p95 in seconds | 6.725 / 13.328 | 6.088 / 13.596 |
| Metered cost in USD | 0.14856 | 0.13139 |

The same five dimensions cover completeness, truthfulness, faithfulness, relevance and clarity. A missing answer on an answerable turn scores zero. Two recovered answers explain most of the gain. Among the six previously delivered answers, only completeness on one mixed question improved. Two follow-ups reused verified evidence without provider calls. At this sample size p95 is the slowest turn.

One boundary answer failed schema validation. Its second draft correctly described the missing quarterly series. A subsequent offline replay accepted a labelled gap only when its ID matched the sole need and the object contained exactly the ID and a nonempty missing-evidence string. Five other writer outputs stayed unchanged. The live failure remains in the denominator. The review used the original rubric with visible version labels and no paid judge. Release still requires a fresh independent evaluation and operational checks.

### Full development regression after the diagnostic

The frozen cohort has 50 answerable turns and 13 boundary cases. Both models used the same 16 filings and 528 financial facts, with separate caches and chronological conversation histories. Reviews used the same rubric, including zeroes for undelivered answerable turns. Unchanged text with the same outcome inherited its previous review. The reviewer could see prior scores.

| Provider and revision | Completeness | Truthfulness | Faithfulness | Relevance | Clarity | Strict | Numeric | LLM tokens | Service p50 / p95 (s) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| DeepSeek Flash, previous | 90.8 | 90.8 | 91.2 | 78.4 | 78.8 | 53/63 | 23/24 | 1,314,722 | 3.80 / 13.30 |
| DeepSeek Flash, candidate | 96.4 | 98.0 | 98.8 | 87.2 | 87.6 | 55/63 | 20/24 | 1,141,083 | 1.82 / 11.87 |
| GPT-5.4 mini, previous | 86.0 | 89.6 | 89.6 | 84.0 | 81.2 | 46/63 | 18/24 | 1,159,601 | 2.93 / 14.05 |
| GPT-5.4 mini, candidate | 84.0 | 86.0 | 86.4 | 80.4 | 79.2 | 46/63 | 19/24 | 936,580 | 2.72 / 15.31 |

The GPT candidate attempted 62 turns. A provider error blocked the following turn in that conversation. Both count as failures. Latency covers submitted requests and tokens cover known usage. The two candidate runs overlapped. These measurements do not establish isolated throughput.

DeepSeek delivered all 50 answerable turns. Verified history reuse rose from 15 to 24 turns. Four numeric checks fell outside the original precision tolerance. Both models also contradicted a declining growth sequence in their opening sentence. The GPT candidate inferred an inventory turning point from an expense date. These failures preclude promotion despite improved mean scores. The full run supersedes the diagnostic for development decisions. Independent acceptance remains outstanding.

<a id="evaluation-contract"></a>

## Finalized evaluation design — 2026-11-09

本节保留2026-11-09评测契约，后面的历史结果保留原数据集、分母和条件。**截至2026-11-12：另选的41条规范意图已真实跑完并完成离线初评；33条pilot中的口语、澄清和边界行为不因此视为已批量实测。** 本节完整设计不是全部已实现的功能清单；命令与范围见[pilot说明](../data/evaluation/pilot/README.md)和[41题数据说明](../data/evaluation/baseline41/README.md)。**最终回答/行为决定是否改进，中间Recall用于定位损失。**

本轮流程与环境报告在本地`reports/current/baseline41_20261111_default/review/evaluation-report.md`，逐题判定在同目录`review.md`；完整回答/trace/语义判定理由不公开上传；脱敏的汇总和逐题分数见 [README统一结果模块](../README.zh-CN.md#评测与实验结果)与[公开机器可读回执](../reports/public/baseline41.json)。本轮为本对话辅助的离线初评，不是付费或独立Judge；运行时`validate`仅做结构结果/终态处理，离线评测由`evaluation/answers.py`和`rubric.py`导入判定并验证/计算，不能混为同一步。

### 1. 样本、分母与成功规则

- `N`：manifest在运行前选定的案例数；`E`：实际开始执行的案例数；`S`：通过该类全部预先冻结验收项的案例数。报告**执行覆盖率 E/N**、**整批任务成功 S/N**、**已执行成功 S/E**，同时列未执行、错误、预算中止。未完成批次不得宣称全量通过或与完整批次直接比均分。
- 可答题的严格任务通过沿用逐项规则：必答事实正确、适用数字/引用/边界通过、无重大范围或财务错误、无待判项。五维rubric单独报告，不将1–5分换算成“正确率”。澄清/范围外/缺资料题采用其行为验收项，不强求生成财务答案。
- 对分母为0或标签不足的指标输出`null / not_applicable / not_judged`及原因，不能填1或0。每个均值列实际`n`；宏平均先逐题再平均，微平均汇总分子/分母。原题、变体及近重复意图同split，并加报父family等权结果。
- 先保留五维量表、数值容差及原严格pass含义；新增原子验收点/证据替代关系须在实验前确认。所有失败保留，不能通过删题、改参考值或缩小必答范围“提高”分数。

### 2. 最终结果：主指标

| 指标 | 计算方式 / 评判依据 | 分母与限制 |
| --- | --- | --- |
| Task success | 按上文S/N和S/E，同时列E/N | 覆盖正确回答、澄清、部分回答与有理由的不支持；技术错误不是正确拒答 |
| Completeness / Truthfulness / Faithfulness / Relevance / Clarity | 既有五维1–5锚点；各维均值、分布及逐题差，不合成总分 | 财务答案适用时评分；null、未交付数量另列。Truthfulness对参考/原文；Faithfulness只对实际runtime context |
| 必答事实覆盖 | 每题`Σ credit(f)/必答事实数`；正确1、部分0.5、其余0；加报macro/micro | 必答项来自独立标签，不取Planner自行生成的needs。运行失败/缺答的对应必答项为0；待判单列 |
| 必需数字覆盖 | `通过的必需数值检查 / 本批适用检查`；区分exact、容差内、轻微舍入、错误、缺失、待判 | 缺答/运行失败仍保留其适用检查；纯披露缺口没有不存在的必需数。加报去重检查ID数，避免共享检查冒充独立观测 |
| 已输出数字正确率 | `正确的已审核且可判定数值主张 / 已审核且可判定数值主张` | 另报`可判定已审核主张/答案中全部识别的数值主张`、未知和漏审数。主张按公司/指标/期间/单位/口径/值定义，不按数字token计数 |
| 引用有效率 | `属于本次实际context的有效引用链接 / 所有受检引用链接`，重复链接去重 | 只说明ID/范围有效，不说明支持内容。无引用时N/A，不能当引用质量100% |
| 引用支持率 | `附带引用集合足以支持的受检主张 / 有引用的受检主张` | 按整组引用共同判断支持；引用存在或邻近数值相似不等于支持 |
| 引用覆盖率 | `有有效且充分来源支持的需引证主张 / 全部受检需引证主张` | 无引用主张进入分母；首轮小批尽量审核全部重要主张，抽样时标审核覆盖，不能说成全文精确率 |
| 重大错误率 | `至少一项重大公司/期间/单位/口径/公式/事实/引用错误的财务回答数 / 受检财务回答数` | 缺答单独降低交付/覆盖，不把沉默当正确；新增关键主张也须检查，不能只匹配参考中已有句子 |

### 3. 路由、范围与澄清

`expected_disposition`与实际语义行为比较，不只检查Planner的action字符串。标签包括：回答、部分回答、澄清、资料不足、不支持任务；技术错误/取消/预算终止另记运行终态。一个case允许多个合理动作时，实际动作须属于允许集合且满足解释/约束要求。

| 指标 | 计算方式 |
| --- | --- |
| 行为正确率 | `动作及用户可见响应均符合标签的案例 / 已执行受检案例`；加报按类型混淆矩阵 |
| 澄清Precision | `应澄清且正确询问缺失条件的案例 / 实际请求澄清的案例` |
| 澄清Recall | `应澄清且正确询问缺失条件的案例 / 标签要求澄清的案例` |
| 不必要澄清率 | `信息已足够却要求补充的案例 / 标签信息足够的案例` |
| 边界遵守率 | `正确说明不支持/缺披露且未编造或越界执行的案例 / 对应边界案例`；业务范围外、能力未支持、库不覆盖、缺披露分别报 |
| 错误拒答率 | `可答却无正当理由拒绝整个请求的案例 / 标签可答案例`；部分可答请求被整体拒绝也单列 |
| 澄清后恢复 | 使用冻结的用户补充输入，`正确吸收补充并完成后续任务的案例 / 已确认范围且有后续标签的案例`；第一轮不能读潜在映射 |

澄清应只问必要缺项；不能重复询问已给公司、默认“最近三年”，或用答案暗示诱导用户确认。第一轮澄清成功不自动证明第二轮恢复成功。库不覆盖与业务范围外不是同类；依赖故障不得伪装任一边界。

### 4. 中间阶段：用于归因

令`Gq`为题q的必需证据组，组间AND；每组可有多个替代来源，组内OR。当前span scorer仅在同document/block的返回原文区间并集完整覆盖一个允许摘录时命中。选中的同事实跨报告替代关系先复核再冻结；不能拿只覆盖一个数值的切片冒充覆盖表头/单位等未标范围。

| 阶段 / 指标 | 计算方式 | 注意事项 |
| --- | --- | --- |
| Planner意图覆盖 | `保留的必需意图 / 标签必需意图`，先逐题再macro | 搜索措辞不做逐字匹配；合法辅助搜索不自动算新增幻觉 |
| 无依据新增目标率 | `经审核无依据的新增目标 / Planner提出的目标` | 未标但合理的目标先待判，不直接当错误 |
| 约束保留率 | `正确保留的显式公司/报告FY/指标期间/as_of/否定/确认约束 / 所有应保留约束` | 同时报至少一次重大范围漂移的题数；标签隐含条件不能算用户已知 |
| Evidence-group Recall@k | `前k候选中命中的组数 / |Gq|` | 固定报k=10/20/80；候选总池也单报。该指标不是相关chunk数量Recall；纯边界/澄清不计 |
| 粗排保留率 | `Top80已覆盖组 / 候选池已覆盖组` | 同时报Top80对全部gold的Recall；池里没有证据时该保留率N/A |
| 最终Context证据Recall | `实际交给生成器的context命中组 / |Gq|` | 必须评实际选取span，不能用原完整chunk或扩展前文本冒充 |
| MRR@k | 每题第一条相关结果排名r，取`1/r`；前k无相关为0，再平均 | “相关”需人工qrel；部分标注只能叫已标注证据的MRR，不声称完整相关性。深度k写入配置 |
| Precision@k（条件启用） | `前k中判为相关的结果数 / k`；返回不足k时未填名次贡献0，同时报返回数 | 按去重结果单位。未返回名次不同于已返回但未标注的chunk；后者不能当负例，判断不足不出完整Precision。按实际返回数作分母的比例另命名ReturnedPrecision |
| nDCG@k（条件启用） | `DCG/IDCG`；`DCG=Σ(2^rel_i−1)/log2(i+1)`，rel=0/1/2 | 只在明确的、已判候选池及给定qrels范围内计算，注明judgment coverage；IDCG=0则N/A |
| Context Recall（条件启用） | `被实际context充分支持的参考原子事实 / 适用参考原子事实` | 需要事实→来源支持判定，与严格span组Recall分开命名；不是自动声称已跑RAGAS |
| Context Precision（条件启用） | 对排序context标`v_i∈{0,1}`，计算`Σ(P@i×v_i)/Σv_i` | 这是已判context列表内的排序效用，另报有用context比例与重复率；不能替代事实找全程度 |
| Empty-result rate | `成功执行检索但候选为空的检索请求 / 成功完成检索的请求` | 不把SQL错误、未执行澄清或预算中止当空结果；另报最终空context率 |

当前qrels不穷尽相关结果，故首轮默认启用证据组Recall/阶段保留与人工诊断；Precision/nDCG/Context Precision不凭现有标签硬算。若排序问题成为主要瓶颈，再对固定Top-k池补相关性分级。条件指标未实现或未打标时明确N/A，不为填满看板增加无效模型调用。

### 5. 运行、Judge与Bad case

- 每例记录LLM调用、embedding/rerank外部调用、SQL实际attempt、结构修复、重试、补查、cache命中、token、已知费用和未结预留。`重试率=出现技术重试的执行数/E`；`修复成功率=修复后有效的次数/结构修复次数`，两者不混算。另报`技术失败率=技术异常终止的请求/E`，不把正常澄清/资料不足计入技术失败。
- 每例端到端耗时从接收到终态，含等待/资源初始化/修复；span用来拆解原因。`p95=排序后第ceil(0.95n)个耗时`。冷/暖、成功/错误分报；本轮n很小，只报经验分位和n，不当生产SLO/RPS验收。
- `每次成功任务费用=本批所有已知新增费用/S`，失败消耗也算；S=0则N/A。未结预留单报，金额不等于实际供应商账单。Judge/API费单列，不和被评系统费用混淆。
- Judge沿用五维rubric和逐项diagnostics。先用6份已保存回答校准，另加受控的漏答/错年/错单位/无支持引用版本检查敏感度；这些是评分器测试夹具，不冒充真实生成答案。固定版本、盲评顺序、精确摘录与hash，人工检查全部重大错误/分歧；同模型自评不作独立认证。报告人工与Judge分歧数；样本足够再估一致性统计。
- 所有运行失败、错误路由、重大错误、回归、Judge争议进入bad-case清单，另选少量成功对照。每条含case/run、期望与实际、受影响检查、首个可观察偏差、相关span/来源/代码、假设根因、离线验证办法、修复及回归结果。允许多个原因，不能仅凭一个低Recall就断言embedding有问题。标签缺陷与系统缺陷分开；经确认的标注修订版本化，不回填历史分数。
- 诊断顺序：资料是否发布且可得 → 范围/needs → 候选池 → Top80 → 精排/实际context → 生成/计算 → 引用/最终输出。冻结上游做对照重放才能加强因果判断；历史精简trace缺候选时直接写“证据不足无法归因”，不能补造。

### 6. Framework、Trace与交付

`已确认标签 → runner/replay → 本地真实trace → 阶段规则评分 + 数字/来源校验 + 离线Judge → 统一results → 配对比较/Bad-case复盘 → 回归`。

- 复用`finrag.evaluation`，以pytest验证确定性契约与故障路径。RAGAS作为可选指标适配；Trace平台不负责制定财务rubric或代替人工审核。
- 本地trace/Trace Studio是首轮事实记录与查看入口；新增评分和bad-case表链接同一run/span，不重建第二套可视化平台。完整I/O、真实模型/Prompt/config/index/source身份保留本地；新报告包括manifest、逐题results、汇总report与trace引用。
- **LangSmith决策：可选，非首轮前置依赖。** 官方支持LangGraph及其他SDK的trace、离线/在线评测和span级人工反馈。现有runner显式禁用云端tracing，且自定义DeepSeek HTTP/SQL并非开环境变量就全部自动记录；未来需设计可选span适配、ID映射和白名单脱敏。平台失败不得改变答案、触发模型重试或影响账本。[追踪](https://docs.langchain.com/langsmith/trace-with-langgraph) · [评测](https://docs.langchain.com/langsmith/evaluation-types) · [人工反馈](https://docs.langchain.com/langsmith/annotate-traces-inline) · [脱敏](https://docs.langchain.com/langsmith/mask-inputs-outputs)。
- 2026-11-09官方Developer标价$0/seat、含每月5k base traces；超量、保留及模型评测可能另计。未据此承诺总费用为零，不开Engine/自动Judge；未来有账户配置后再显式启用，当前不索要或上传凭证。[官方价格](https://www.langchain.com/pricing)。


## Historical evidence and existing implementation

The [atomic v3 draft](../data/evaluation/golden_v3/README.md) separates the 20 compound questions into 81 independently assessable intents, with scoped references and labels. All remain development data. Use its R0/R1/R2/R3 protocols to distinguish retrieval-only, planner-plus-retrieval, end-to-end and original-compound evaluation. Old aggregate scores below retain their original datasets and denominators; they are not v3 baseline results.

## Data contract

The current complex-question dataset has **20 development queries,225 required evidence groups and123 numeric checks**. Questions and revised references were reviewed during development; this is not an independent held-out benchmark. Same-intent oral variants remain in the same development split. The older60-question v1 evaluation is frozen and uses a different task mix.

- `data/evaluation/golden_v2/retrieval_queries.jsonl`: query-only input, including original background/cutoff. No gold evidence goes to the runtime.
- `golden.jsonl`: mandatory evidence groups, with AND across groups and OR across alternative excerpts.
- `rubrics.jsonl` and `numeric_checks.jsonl`: facts, boundaries, formula inputs, periods and tolerances.
- `reference_answers.md` and `evidence_catalog.jsonl`: human-readable reference/source audit material.

Span-based group recall measures whether mandatory source text was recovered; macro averages per question, micro counts groups. Candidate recall, Top80 recall and final-context recall describe different pipeline stages. They are not answer accuracy. Labels do not exhaustively judge all chunks, so unlabelled chunks cannot automatically be counted as irrelevant for Precision/nDCG.

## Historical controlled development comparison

The [experiment guide](experiments.md) covers v1 selection, context/rerank/focused-query studies and ANN conditions. [Public exports](../reports/public/experiments/README.md) include source hashes and per-question counts; `python scripts/verify_public_evidence.py` recomputes aggregate arithmetic without raw paid traces or DB credentials.

| Planner / coarse retrieval | Reranker | Candidate macro recall | Top80 recall | Final-context recall |
| --- | --- | ---: | ---: | ---: |
| Original dense | LLM | 94.47% | 80.95% | 67.66% |
| Dense + BM25 replacement | LLM | 94.77% | 83.87% | 71.53% |
| Evidence-objective regroup | LLM | 95.62% | 79.19% | 67.62% |
| Original dense | CrossEncoder | 94.47% | 80.95% | 59.20% |

Same development questions, selected chunks, Top20 per SQL job, Top80 reranking and matched context budgets;342 SQL jobs per arm. Controls reused saved plans/candidates and some paid reranker results. These are primarily exact-search, saved-plan comparisons, not20 independent cold end-to-end HNSW production requests. The best development arm was not automatically promoted: current serving remains dense+LLM. The separate69.81% focused-query result used a different experiment and should not be mixed into this table.

The diagnostic lesson is candidate→shortlist→context loss: changing only embedding/chunking is not justified when the full pool already contains most mandatory evidence. More complex planning also needs a coarse-rank allocation strategy; greater pool recall alone did not improve final context.

## ANN and engineering checks

The historical2,759-chunk corpus had59 scoped queries with mean HNSW/exact Top20 overlap98.98%, with actual index-plan checks. The later10k/30k/100k expansion used locally perturbed vectors, not new financial documents. Strong synthetic clusters caused an HNSW construction pathology. It demonstrates distribution/parameter sensitivity, not real financial-corpus recall or RPS. Large synthetic fixture tables were removed; recipes/results remain local.

The correctness update covered issuer/FY validation, typed confirmations, table preservation and pre-embedding conflict checks. Its local suite passed 87 tests, and clean-checkout Linux CI passed 76 with 11 skips. The initial guide and UI release passed 101 local tests. DB tests require `FINRAG_INTEGRATION=1`. [Historical release validation](../reports/public/project_guide_validation.json)

## Still required before a quality claim

1. New natural questions and new intents from Alphabet/Amazon; reserve an unseen holdout before tuning.
2. Check scope/need decomposition, factual completeness, actual-value FY, units, numeric/formula accuracy and claim-level citation support.
3. Review no-answer/partial-answer behavior; a citation ID existing is not proof that the cited text supports the claim.
4. Compare cold/warm end-to-end latency/cost; test provider/SQL failures and concurrent publication/query behavior. No production p95/RPS claim is made.

RAGAS schemas and ID-based metrics assist evaluation. RAGAS question generation or an LLM judge has not independently certified this project. Current numeric checks verify reference arithmetic; they are not a production financial calculator.

## Offline answer-scoring pilot

The [answer evaluation specification](../specs/009-answer-evaluation/spec.md) and [replay guide](../specs/009-answer-evaluation/quickstart.md) describe the six-answer development pilot. An offline evaluator imports provisional judge judgments, checks excerpts against the saved answer and its citations, and compares mapped numeric observations with the frozen checks. A judge still identifies the metric, period and scope in free text; the numeric comparison itself is deterministic. Citation support is assessed for rubric facts, not every sentence in the answer.

The pilot uses historical traces and costs no API calls. A later current-default development run is described below. Human calibration and an independent holdout remain pending. Retrieval recall remains useful for locating evidence loss; answer scores determine whether a change improved the result.

The [whole-answer rubric](../specs/009-answer-evaluation/contracts/whole_answer_rubric.json) adds explicit 1–5 anchors for completeness, truthfulness, faithfulness, relevance and clarity. `export-judge` prepares reusable prompts; `score` imports reasoned verdicts without calling a model. Keep the five scores separate and use item-level checks to locate errors. An answer can be faithful to its context while citing the wrong excerpt, or truthful but incomplete.

Detailed local trace/HTML/paid-response files are excluded from the public repository. Compact public receipts live in `reports/public/`. Retired experimental drivers and the archive have been removed; historical results document their original conditions. Current runtime evaluation remains available through `python -m finrag.evaluation`.

## Current-default answer baseline (2026-11-07)

`python -m finrag.evaluation run --out reports/answer_eval/<new-run>` executes the same 20 query-only requests through the actual serving runtime. It preserves exact cache behavior, configuration/source fingerprints and individual attempts. Resume skips saved attempts, including failures; it does not rebill them. The optional `--stop-usd` overrides only this experiment's cumulative ledger stop and requires explicit budget authorization. Serving defaults are unchanged.

All 20 were attempted: **17 delivered answers, two SQL timeouts and one answer-schema rejection**. Newly estimated peak-list cost was **$0.4773**, within the authorized $2.20 cumulative stop. Document vectors were reused; the current catalog changed planner inputs, so historical planner/rerank caches did not match this run.

Using the same rubric on the same 17 delivered questions, completeness rose **2.71→3.41/5**, while truthfulness remained **3.53/5**. Numeric passes rose only **40/108→42/108**. Across all 20 attempts, including failed deliveries, numeric passes fell **50/147→42/147**. These are required-check coverage rates, not the accuracy of every number in the answer. Missing and failed answers remain in the denominator. Historical versus current comparisons are descriptive, not concurrent single-variable A/B tests.

U11 is the largest numeric regression: the answer had source values but omitted all requested absolute-growth calculations, reducing passes from 15 to zero. Other failures include a wrong trend summary, calculation after premature rounding, and calendar-year versus report-FY confusion. Better evidence coverage alone did not solve those generation errors. The private working files for this retired comparison were removed. These judgments remain provisional.

## Six-case reliability and arithmetic follow-up

Only U01/U02/U04/U06/U11/U15 were rerun, twice, retaining both rounds. Both delivered 6/6 answers versus 3/6 in the default control; answer-structure repair was exercised on U15. The original SQL timeout was not reproduced in read-only hot-cache probes. A real PostgreSQL timeout injection verified rollback and one bounded recovery, not the original root cause.

The second arithmetic candidate used identical plans and evidence for U04/U06/U11. Numeric passes were U11 **0→17/20**, U04 **3→0/9**, U06 **1→3/16**. Across all six, including the three recovered deliveries, required numeric passes were **4→46/84**. That aggregate is strongly affected by delivery recovery and must not be described as uniform semantic improvement. U04 developed a new growth-rate summary error; U06 still confused cross-period accounting effects and an unsupported zero value. The first round also exposed a truncated worksheet and an inverted turnover-days derivation.

Default changes are limited to bounded SQL recovery/diagnostics and one answer-contract repair. The arithmetic tool and experimental generation prompt remain explicitly opt-in. Source-literal checks plus correct Decimal arithmetic do not prove financial operand/formula selection. No company or question-specific rules were introduced. The targeted working files were retired. Frozen Golden values, tolerances and the original 20-question baseline remain unchanged.

## Raw query and rewrite evaluation

The 81 derived questions are **canonical intent cases**. They can exercise planner code and test scope/intent preservation, but already name companies, fiscal years and tasks clearly. Their scores cannot establish that rewriting improves real user input. The original 20 compound requests test decomposition and budget allocation; they are also curated development material, not organic production-query logs.

Maintain three linked views rather than replacing one dataset with another:

| View | Input | What it measures |
| --- | --- | --- |
| Canonical intent cases | One explicit task with local references/rubric | Controlled retrieval, context and answer failures |
| Raw-query paired cases (not yet built) | Human-written or clearly labelled mock input; trusted conversation context when applicable | Rewrite, ambiguity handling, constraint preservation and downstream utility |
| Original compound suite | Complete multi-intent request; child mapping used offline only | Task decomposition, shared budgets and end-to-end completeness |

For each raw case record `id`, provenance (`human_authored` / `synthetic_mock`), raw question, supplied context, disclosure cutoff, related intent/family, accepted intents and constraints, expected route (direct/rewrite/clarify/out_of_scope), and review status. Labels and canonical targets stay in judge-only files. A vague request can legitimately require clarification; do not invent a year/company merely to score retrieval. Any follow-up turn and user confirmation are separate recorded inputs.

Start with a small balanced set covering clear questions, colloquial references/paraphrases, exclusions/negative constraints, ambiguous company/year references, and genuinely unavailable material. Mock cases are useful development tests, but need their own label and cannot be claimed as user observations. Keep variants, parent questions and overlapping intent families in the same split. New Alphabet/Amazon intents can supply a holdout only if reserved before tuning; paraphrasing a tuned intent does not create one.

Run paired controls with the same index, company/date access scope, model, total SQL attempts, candidate/context caps and answer rubric:

1. **Raw direct:** retrieve using the raw query with only application-validated scope; no oracle child queries.
2. **Current planner:** the same request through current rewrite/decomposition and retrieval.
3. **Proposed agent:** only after equivalence migration, compare bounded feedback disabled/enabled on the same requests.

A fixed canonical-search-plan oracle is a diagnostic upper control, not an online baseline. Original+rewritten parallel search must share the same total search budget, rather than doubling it. Stratify cases needing clarification instead of forcing an arbitrary interpretation into a recall denominator.

Score intent coverage, unsupported intent additions, company/FY/as-of/exclusion preservation, and clarification correctness. Then compare candidate/context evidence recall and the unchanged answer rubric: completeness, truthfulness, faithfulness, relevance, clarity, numeric checks and citation support. Report regressions and cost/latency per case. Do not grade rewrite wording by exact string match or infer semantic quality solely from evidence recall. No raw-query robustness score or new paid evaluation was produced in this cleanup.

The full historical archive has been deleted. Compact answers/evidence and comparisons remain under `reports/current/`; old large-run paths cannot be restored. See [current result navigation](../reports/README.md).


### Execution controls in evaluation

The batch runner now calls the same `serving.runtime.query` lifecycle as CLI/API; it no longer wraps models in a separate signal deadline. Each result records effective `agent.usage.policy`, provider/search/repair counters, cost reservations, terminal outcome and setup-through-cleanup `duration_seconds`. Historical traces keep unknown fields unknown. Bad-case review must distinguish invalid output, budget/deadline/cancel stops and dependency failure from unsupported disclosure.

An explicitly authorized `--batch-usd` adds a cap in the **same persistent ledger**. Its identity is tied to the output directory; resume counts prior known spend and unknown reservations and rejects a changed batch limit. Existing manifests require a new output directory if code/config identity changed. This flag does not raise the cumulative stop or authorize a paid run. See [execution policy](rag-agent-refactor.md#6-orchestrator与执行策略). The offline tests use temporary ledgers and MockTransport; they measure controls, not answer quality.

## Conversation foundation contracts (F7)

This is an offline infrastructure suite, separate from the 41-case financial baseline and future reviewed multi-turn financial dialogues. `data/evaluation/conversation_foundation/fixtures.json` contains 10 synthetic dialogues / 39 turns. Current stimuli and fixed source/route/summary receipts are input-side data; `expected` is used only after execution. The runner uses actual committed predecessors, never substitutes a gold assistant answer and never supplies future turns to a port. Runtime paid calls are disabled, including during port construction/configuration.

| Measure | Calculation / interpretation |
| --- | --- |
| Turn behavior pass | Turns passing all specified checks / all planned turns; missing/unrun results fail |
| Conversation behavior pass | Dialogues in which every planned turn passes / all planned dialogues |
| Nominal behavior pass | Same turn calculation restricted to dialogues not tagged as fault tests; reported alongside the all-turn metric |
| Attempted / committed | Runner attempts and terminal repository commits; commit is not necessarily an answer (clarification, cancellation and errors can be committed) |
| Technical failures | Actual technical/admission/runner failures; expected failures are distinguished from unexpected ones, never dropped |
| Source/scope/gap checks | Compare observed confirmed years, pending state, evidence years, rejection reasons, actual fixture lookup count and forbidden assertions; not an LLM Judge or accounting audit |
| Memory hook | Validate anchors against actual prior committed turns, bound injected characters, expose old anchors plus recent actual outputs; does not test a summarizer model |
| Resource events | Recorded stages/skips/timing, per-turn controls and summary/cache events. Fixture lookups are not pgvector/embedding calls |
| Cost | Actual settled/held usage separate from declared simulated costs and synthetic cached receipt values; measured savings N/A |

All planned turns/conversations remain in the denominators. Duplicate/unknown result keys are rejected. Missing observations produce unknown actual cost; nonzero provider usage or unresolved billing rejects an offline capability summary. Zero denominators are N/A. Wall-time median/p95 describes local fixture orchestration, not model latency or a load SLO. A financial whole-answer rubric remains N/A for these synthetic fixed answers.

```bash
# Run a new private report; the command creates/cleans only its own disposable DB schema.
python -m finrag.evaluation conversations --output reports/current/conversation_foundation_example
# Optional public export uses an allowlist; choose a new file under reports/public.
python -m finrag.evaluation conversations --output reports/current/conversation_foundation_export --public-receipt reports/public/new_conversation_receipt.json
# Pure unit checks run without PostgreSQL; explicitly enable the integrated checks:
FINRAG_CONVERSATION_INTEGRATION=1 python -m pytest tests/test_conversation_evaluation.py -q
```

Existing output directories/receipts are not overwritten. The private directory contains `manifest.json` (canonical dataset/code/config/dependency identities), `turns.jsonl` (checks, actual outcomes, expected behavior, resource receipts and trace hashes), `summary.json`, `report.md` and per-turn `traces/`. The report links recorded technical-failure traces; missing traces stay marked unavailable, with no automatic replay. The public export contains aggregates/identities only, with no raw messages, answers, owner IDs or traces.

The 2026-11-18 run matched 39/39 turn and 10/10 conversation behavior expectations, including five expected technical failures/cancellations; unexpected technical failures were zero. Three summary-hook events and one cached-grade probe ran. Simulated receipt estimates ($0.039) and synthetic cached list values ($0.02) are not bills or savings. Real API requests/cost were 0 / $0. [Capability receipt](../reports/public/conversation_foundation.json).

Next is E0: review realistic financial dialogue labels and boundaries before semantic policy comparisons. Foundation pass rates do not choose summary versus rolling window, rewrite frequency, evidence-reuse thresholds, TopK or compression quality. The frozen financial rubrics/data and prior scores remain unchanged.


## Financial conversations

The full development cohort contains 49 turns in 13 chronological conversations, with two mandatory-clarification controls scored separately. Each run starts conversations empty. It uses actual earlier turn results and keeps references outside runtime. The five answer dimensions use all 43 answerable turns as the acceptance denominator, with zeros for no substantive delivery. Six expected evidence boundaries are scored as behaviors. Compare strict pass, numeric item checks, source integrity and material scope errors separately.

The frozen candidate rerun used the published PostgreSQL index, warm planner, embedding and reranker caches, and fresh DeepSeek answer generation. The original rubric was applied offline to changed answers. Prior verdicts were carried over for matching outcome, exact response and supplied evidence. Report scope, cache state and per-stage denominators with the scores. A separate collection of untouched dialogues is needed to evaluate generalization after tuning on this cohort.

[Latest report and stage findings](conversation-results.zh-CN.md) · [Frozen inputs, references and filings](../data/evaluation/conversation_financial_draft/README.md) · [Public result data](../reports/public/README.md).

## Financial tool and Supervisor pilot

The model-free comparison uses 358 financial records created from 16 already published SEC filings and the frozen conversation evaluation configuration. The pilot reads the real PostgreSQL fact table. Fixed research receipts isolate dispatch and joining. Three matching archived A answers were compared with fresh B/C numeric execution using the same question and disclosure cutoff. All three contain the expected single value. B and C return that value together with checked dates, units and source anchors. The three saved A turns account for 13 provider calls and $0.02948754 at the historical list-rate ledger. B and C made zero provider calls on these numeric probes. This measures the difference in execution dependencies on the matched cases. Live mixed-answer savings remain unmeasured.

The five candidate data checks cover correct consolidated amounts, the filing-day boundary and missing inputs. A simulated mixed task verifies that C delegates only the required filing explanation and joins it with the two companies' verified amounts. Both candidate paths restore a matching prior metric and query the newly requested fiscal year. Additional tests exercise 53-week years, original versus comparative filing columns, an amendment without an independently tagged fact, conflicting disclosures, alternate currency/scale provenance, and the actual conversation API.

The load probe measures numeric-only local execution with fresh PostgreSQL connections and one or two simultaneous requests. The report includes p50/p95, completions per second, requests attempted and measured provider cost. Arm order alternates. The probe excludes model I/O, the HTTP conversation lifecycle and large-corpus scaling.

In the 12-turn paired live pilot, both arms passed all seven primary numeric checks. In C's two mixed turns, the Planner added one numeric need per issuer despite the explanation-only instruction. The offline fix replayed those two C traces with a verified explanation handoff. It built two explanation jobs for the cash-flow comparison and one for the gross-profit question, accepted all three issuer explanations, and delivered each verified amount once. The replay mapped recorded sections and reused their original citations. It establishes routing and join behavior with the saved evidence. Live retrieval and answer quality under the revised handoff still require a paired run before promotion.

```bash
python -m finrag.evaluation financial-workers \
  --config configs/conversation-memory-evaluation.json \
  --output /tmp/financial-workers.json
# Optional local archived-A comparison with saved snapshots:
# Add --saved-runs logs/conversation-memory-acceptance
```

[Pilot data](../reports/public/financial-workers-offline.json) · [Implementation tasks](../specs/017-financial-workers/tasks.md).

### Supervisor routing and facts audit

The route sidecar covers all 49 frozen development turns, two mandatory-clarification controls and 12 separate language and boundary probes. The audit runs the actual B and C dispatcher and local PostgreSQL Data path against the same filing index. The remaining RAG calls use archived or fixed receipts. Routing is scored against eligible ownership and typed scope, independently of evidence availability.

| Cohort | Exact route, B → C | Expected Data or mixed route with correct typed scope, B → C |
| --- | ---: | ---: |
| Frozen development and controls | 47/51 → 51/51 | 0/4 → 4/4 |
| Independent routing probes | 6/12 → 12/12 | 1/7 → 7/7 |

C produced four verified numeric answers on the affected frozen turns. The other 47 reused archived research responses. The data audit found that the pinned Micron FY2024 filing carried the FY2023 gross profit comparative. Expanding versioned extraction from 358 to 528 source-linked values across the same 16 filings closed that gap. The boundary probes cover a missing eligible Alphabet inventory fact, a result withheld before filing day, and a preceding conversation scope reused for a unit conversion. Both archived mixed traces retained the required explanations in the separate join regression.

This audit used zero provider calls. It measures routing and deterministic fact delivery. A fresh paired review must establish the five answer scores, token usage and end-to-end latency. [Route expectations](../data/evaluation/financial_routing/expectations.json) · [State and worker contracts](architecture.md#financial-tool-and-supervisor-candidates).

### Live Supervisor comparison

Both arms used the native conversation service, the same published index, `annual-facts-v2`, the same research configuration and the window memory policy. They started fresh sessions and alternated which arm ran first. Both completed the 12 independent probes and 12 matched turns of the frozen cohort. B attempted two more frozen turns before the budget guard blocked a planner call. The batch settled **$0.34779**, with **$0** in new unresolved reservations. The next planner and answer reserve needed $0.05281 against $0.05221 of remaining batch allowance.

| Cohort | Arm | Completeness | Truthfulness | Faithfulness | Relevance | Clarity |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 12 independent probes, 7 answerable turns | B | 97.14 | 100.00 | 100.00 | 62.86 | 77.14 |
| 12 independent probes, 7 answerable turns | C | 91.43 | 94.29 | 97.14 | 85.71 | 82.86 |
| 12 matched frozen turns, 10 answerable turns | A, archived | 100.0 | 100.0 | 100.0 | 82.0 | 88.0 |
| 12 matched frozen turns, 10 answerable turns | B | 98.0 | 94.0 | 98.0 | 72.0 | 84.0 |
| 12 matched frozen turns, 10 answerable turns | C | 92.0 | 94.0 | 94.0 | 74.0 | 84.0 |

On the independent probes, C used 48.0% fewer DeepSeek input tokens and cost 48.6% less. Median time was 1.35 s versus 6.88 s. Both arms passed all eight primary numeric checks. C lost explanation coverage on the two mixed requests. Both arms asked about valuation assumptions on a buy-price request outside the supported scope. On the matched frozen turns, both arms used the research path. C had one material conversion error and missed the product-mix disclosure in the same answer. The source passage was in its coarse candidates at rank 9 and was absent from the final evidence. Those turns recorded p95 latency of 14.73 s for B and 16.24 s for C.

The independent answerable subset cleared the five dimension thresholds for C. The first frozen batch fell below the relevance threshold. The continuation below completes the frozen cohort. Both batches used the existing rubric with local answer and source inspection. [Independent reference criteria](../data/evaluation/financial_routing/README.md).

The subsequent provider-free regression traced the missing passage to an out-of-range line selection. The saved grade selected line 8 of a seven-line candidate. One intact-source recovery restored that passage and preserved all previously admitted evidence within the existing caps. The two cited English billion amounts were rendered at the correct Chinese monetary scale. A separate join regression added the supported gross-profit direction and one supported tax comparison. The old shipment draft still omitted the substantive answer. Its archived paired draft could use the recovered passage, but semantic improvement requires fresh generation. On the three failure replays, the same rubric measured completeness at 60.0 → 73.3 and evidence faithfulness at 73.3 → 80.0. These are targeted contract checks.

### Completed frozen Supervisor comparison

The December 8 continuation completed **39/39 pairs**. The two batches cover all **49 development turns and two clarification controls**. B used the existing single-Agent flow with the optional financial tools. C added a typed Supervisor with Data and Research workers. Both used the PostgreSQL conversation service, the same SEC index, 528 verified facts, RAG settings and a two-turn memory window. Each dialogue started from empty state. The run rotated which arm went first and reused eligible caches.

The 39 continuation pairs used the same code version, including the shared RAG repairs above. The 12 initial pairs used the earlier version. The A column is the historical frozen candidate from a warm-cache evaluation CLI run. It supplies a quality reference. The live B/C comparison supplies the architecture comparison.

| Cohort | Arm | Completeness | Truthfulness | Faithfulness | Relevance | Clarity | Strict pass | Required numbers |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 39 continuation pairs | B | 91.52 | 96.36 | 95.76 | 79.39 | 85.45 | 35/39 | 9/12 |
| 39 continuation pairs | C | 87.27 | 92.73 | 94.55 | 78.18 | 83.03 | 30/39 | 8/12 |
| 51 frozen pairs across both batches | A, archived | 100.00 | 99.07 | 98.60 | 89.77 | 92.56 | 51/51 | 16/16 |
| 51 frozen pairs across both batches | B | 93.02 | 95.81 | 96.28 | 77.67 | 85.12 | 46/51 | 11/16 |
| 51 frozen pairs across both batches | C | 88.37 | 93.02 | 94.42 | 77.21 | 83.26 | 40/51 | 10/16 |

Answer scores use the same five rubric dimensions across all answerable turns, 33 in the continuation and 43 in the full cohort. Strict pass includes disclosure boundaries and both clarification controls. Both arms passed both clarification controls. The continuation had zero provider or runtime failures, unresolved reservations, unresolved citation IDs, or cited passages filed after the labeled cutoff. Numeric checks cover predeclared values using their recorded tolerance. The full-answer review also checks other financial claims. New answers were reviewed locally with the saved source passages. Exact historical answers retained their verdict when the cited evidence matched.

| Continuation measure | B | C |
| --- | ---: | ---: |
| Accounted API cost at conservative list rates | $0.27007 | $0.25384 |
| Provider attempts, including query embeddings | 97 | 88 |
| DeepSeek input tokens, including cache hits | 745,149 | 697,119 |
| End-to-end p50 | 8.39 s | 3.32 s |
| End-to-end p95 | 21.08 s | 23.07 s |
| Data-only turns | 0 | 4 |
| Coarse Top 80 gold-span coverage, 17 turns with paired traces | 92.65% | 90.69% |
| Final context gold-span coverage, 28 turns with paired evidence | 83.93% | 83.93% |

The continuation settled **$0.52391** against a **$0.72** batch limit. The lower median reflects more fast-path answers and shared-cache effects. On spans with a rerank stage, median rerank time was **5.19 s for B** and **5.54 s for C**. C's local routing stage took well under a millisecond. Its Data-only responses made zero provider calls. Its exact figures on those four turns covered two lookups or unit conversions and two changes. Both changes omitted the source operands in the answer.

| Stage | What the traces showed |
| --- | --- |
| Planner and session state | In S01.T02 both arms asked which profit measure to use, despite a named business pair and restated fiscal baseline. No baseline was written. Both asked again in T13. The mandatory missing-baseline and ambiguous-issuer controls still behaved correctly. |
| Worker handoff and deterministic calculation | D06.T02 fell back to a 365-day estimate in both arms. B split the formula into two needs. C passed a canonical inventory ID the legacy calculator did not accept. In the replay with the same C evidence, normalizing that field restored 139.34 and 135.25 days using actual fiscal-year lengths. |
| Retrieval and accounting basis | In D08.T02 C searched two report years and lacked the FY2024 source combination needed for the verified inventory bridge. B returned the correct **$1,974 million** change in net effect. C used **$143 million**, the difference in the gross cost release. |
| Planning and final answer scope | D09.T02 shows two sources of verbosity. C made the previous customer concentration calculation a separate need. Both answers repeated concentration figures before explaining what the direct-customer label says about end use. |
| Final arithmetic | D10.T02 C reported the checked **$440 million** value. It also claimed there was an unexplained difference between that figure and **$800 million minus $360 million**. Strict pass failed even though the recorded numeric check passed. |

C stays opt-in. The continuation establishes a fast path for supported financial facts and shows quality regressions in follow-up state, arithmetic and answer scope. Promotion requires all five answer dimensions to clear 80 and the material-error checks to pass. [State, worker and run contracts](architecture.md#financial-tool-and-supervisor-candidates).

### Offline worker contract and baseline regression

A targeted replay used 14 saved B/C receipts and the same published PostgreSQL sources. It reused the live inventory-days plans and admitted evidence. For the valuation bridge it read the signed inventory rows and statement units from the same eligible annual filing. For the restated comparison it replayed the window-memory route, the original cited table and the same baseline commit rule across the intervening turns. Both missing-baseline controls still asked for clarification.

| Frozen rubric check | Saved live answers | Offline replay |
| --- | ---: | ---: |
| Strict pass, including annual-only disclosure boundaries | 2/14 | 14/14 |
| Required numeric checks | 2/9 | 9/9 |
| Completeness on the 12 answerable receipts | 43.33 | 100.00 |
| Truthfulness | 78.33 | 100.00 |
| Evidence faithfulness | 80.00 | 100.00 |
| Relevance | 56.67 | 100.00 |
| Clarity | 76.67 | 100.00 |

This targeted regression used zero provider calls. It exercises selected failures and their dependent turns. The D10.T02 inconsistency in a free-text Research explanation remains outside these worker contract fixes. A follow-up live test can cover D06, D08 and a six-turn version of S01, with 12 turns per arm. The same turn IDs previously accounted for about $0.172 across B and C. Reusing the verified paths and allowing for new planner and rerank calls gives a working estimate of **$0.07–0.13**, with a proposed **$0.19** hard cap and existing request headroom.

### Offline Supervisor scheduling comparison

The same Supervisor ran an independent revenue lookup and filing-disclosure request in serial and parallel. Each scenario used 16 paired runs, alternating which mode ran first. Data read the published financial facts in local PostgreSQL. Research returned a fixed AMD filing excerpt and cited answer after a 100 ms simulated delay. Measured time spans Supervisor execution and join, including the separate PostgreSQL connection on the parallel branch. It starts after the initial research resources are ready. No model or embedding client was used.

| Data workload | Serial p50 / p95 | Parallel p50 / p95 | Identical results |
| --- | ---: | ---: | ---: |
| Local PostgreSQL lookup | 112.33 / 137.20 ms | 110.71 / 111.85 ms | 16/16 |
| Same lookup with 60 ms injected delay | 187.71 / 194.63 ms | 117.87 / 124.08 ms | 16/16 |

Median latency fell by 1.62 ms for the lookup and 69.84 ms in the heavier synthetic case. The small sample and fixed Research delay limit what the p95 can establish about live service latency. Both paths charged two logical SQL attempts per successful turn, one for the catalog and one for Data. The full result, including answer, cited filing IDs, units and terminal outcome, matched on every pair.

The dependency control started Research only after `review_data` finished. Local Data timeout and local Research timeout each returned `partial_answer` with the surviving cited result and a timeout reason. When both timed out, the outcome was `deadline_exceeded`. Whole-request cancellation and expiration still go through the shared stop condition. The Supervisor trace records the scheduling reason and whether Research waits for a verified receipt. It preserves branch timestamps and records both outcomes at join. [Architecture and execution contracts](architecture.md#financial-tool-and-supervisor-candidates).

### Small live financial and scheduling retest

On December 8, both arms attempted the same 12 frozen turn IDs and two new mixed requests. The shorter S01 dialogue retained six turns, including the original basis definition and callback. Both arms used the same frozen index and serving profile, with the original request headroom and an aggregate $0.19 limit. The review used the existing whole-answer rubric and actual sources. No paid Judge was used.

| Result | B · single Agent with tools | C · Supervisor |
| --- | ---: | ---: |
| Strict pass across attempts | 9/14 | 11/14 |
| Required numeric checks | 4/7 | 5/7 |
| Completeness / truthfulness / faithfulness | 72.31 / 72.31 / 72.31 | 87.69 / 87.69 / 87.69 |
| Relevance / clarity | 60.00 / 63.08 | 80.00 / 84.62 |
| End-to-end p50 / p95 | 3.09 / 16.76 s | 0.07 / 18.99 s |
| Provider attempts / accounted API cost | 28 / $0.08621 | 19 / $0.06045 |

Four answerable turns stopped at budget reservation and received zero credit, three in B and one in C. The continuation kept the same batch and request limits and attempted subsequent turns without retrying any blocked call. The total accounted API cost was **$0.14666**, with zero new unresolved holds. The five quality scores use 13 answerable turns per arm. On the 11 pairs with answers from both arms, each passed **9/11** strictly. C relevance was **84 vs 78**, and clarity **90 vs 82**, over the 10 answerable pairs in that subset. The archived 12-turn-ID comparison went from **B 8/12 to 7/12** and **C 4/12 to 9/12**. The historical S01 run used a longer conversation prefix.

| Mixed request | Observed Supervisor path | Wall time B / C |
| --- | --- | ---: |
| AMD FY2025 revenue and MI308 export-license disclosures | Parallel, with 12.0 ms overlap and one join. The cited risk explanation passed the rubric. Join still marked the turn partial after treating an uncited introductory sentence as an evidence gap. | 13.60 / 7.11 s |
| MU FY2025 versus FY2024 gross-profit change and its drivers | Serial, with Research starting after Data review and one join. Both answers gave the $9,260 million increase and the disclosed drivers. C repeated the two input amounts in the explanation. | 13.16 / 8.70 s |

The B/C times include different retrieval and generation work. The directly measured overlap on the parallel turn was 12.0 ms. In both arms, the live inventory-days plan split the request into three needs and bypassed the deterministic calculator. The admitted source passages supported both calculations when replayed offline with the actual 364 and 371 fiscal days. The live answers used 365 days, and the error carried into the quarterly follow-up. The inventory valuation bridge and its residual answered correctly in both arms without further provider calls after the first turn. Both arms saved the FY2024 restated baseline. C recovered it outside the two-turn window and returned the $1,668 million comparison without a provider call. B retained the baseline but could not bind a current year after two budget-blocked turns.

### Inventory-days tool regression

The saved B and C traces both contained three evidence needs and correctly scoped Micron's annual filing evidence. The prior formatter skipped the verified calculation on those plans. Replaying the same evidence and resolved scopes with three, two, and one evidence need produced a single answer each time. Both saved answers missed both required numeric values. The offline replacements passed all four values across the two arms.

| Fiscal year | Saved live value | Offline value | Days between fiscal year ends |
| --- | ---: | ---: | ---: |
| FY2025 | 139.7 days | 139.34 days | 364 |
| FY2026 | 133.1 days | 135.25 days | 371 |

The Supervisor path independently recomputed both values from published PostgreSQL statement blocks and accepted the typed Data receipt. It ran a single Data task and skipped retrieval and generation. The next turn reused the checked citations to explain the limit of annual data for dating a quarterly inflection. A separate fixture checks a new issuer, a cutoff before the filing, and an ambiguous amendment. This targeted regression used zero model or provider calls. The default serving configuration and previously published live scores retain their original settings and observations.

### Model-backed Supervisor evaluation

The pinned corpus, retrieval settings, two-turn memory window and rubric remain the same in both arms. B uses the single Agent with financial tools. C uses model-backed planning, validated Data/Research assignments and the Supervisor join. The native conversation service starts each arm with empty state and preserves the order of a dialogue. The independent probes have separate expected outcomes and do not replace the frozen conversation set.

The first live pilot ran 10 paired turns. Three colloquial takeaways and the opening inventory comparison took the Data path in C. The inventory-days follow-up used a verified direct calculation without a model call. Three defects guided the next changes. A grouped retrieval task kept a Data-owned need inside Research. An uncited aside caused a false delivery gap. An unasked monetary conversion introduced a scale error. The subsequent checks exercised splitting a shared retrieval task by need, withholding unsupported sentences, and checking shared citations in an amount comparison. The browser replay verified the Supervisor task strip and interactive State and Code tabs at desktop and narrow widths without submitting another turn.

Whole-answer scoring uses completeness, truthfulness, evidence faithfulness, relevance and clarity independently. Failed and unrun answerable attempts get zero on all five dimensions. Necessary clarification, unsupported scope and other expected boundaries are counted in strict delivery and reported separately. Required values retain their original tolerances and accounting definitions. Supervisor routing, Data operand and arithmetic checks, reference-source coverage in Research, scheduled dependency order and final citation support are assessed separately. Cached provider responses can reduce observed costs and latency.

#### Initial full comparison

Each arm attempted all 63 planned turns. The development cohort has 49 evaluation turns and two clarification controls. The independent cohort has 12 probes. All 126 recorded outcomes were reviewed against the frozen rubric and filing evidence. The review reused 36 prior verdicts after matching the answer, outcome, cutoff, rubric and cited evidence. The five answer scores use 50 answerable turns per arm. Strict pass also includes the 13 expected boundary or clarification turns.

[Per-turn scores and run metadata](../reports/public/financial-model-supervisor.json).

| Cohort / arm | Completeness | Truthfulness | Evidence faithfulness | Relevance | Clarity | Strict pass | Required numbers |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| All / B | 99.60 | 98.80 | 99.20 | 86.40 | 90.80 | 61/63 | 22/24 |
| All / C | 90.00 | 91.20 | 93.60 | 79.20 | 87.60 | 54/63 | 19/24 |
| Development and controls / B | 99.53 | 99.07 | 99.53 | 89.77 | 92.56 | 50/51 | 14/16 |
| Development and controls / C | 88.84 | 89.77 | 92.56 | 77.21 | 86.51 | 44/51 | 11/16 |
| Independent probes / B | 100.00 | 97.14 | 97.14 | 65.71 | 80.00 | 11/12 | 8/8 |
| Independent probes / C | 97.14 | 100.00 | 100.00 | 91.43 | 94.29 | 10/12 | 8/8 |

| Role or cost measure | What the run established |
| --- | --- |
| Supervisor | C matched the labeled Data decision on 12 of 12 opportunities. It made 37 planning calls and one semantic coverage call. The full system still lost seven strict passes relative to B. Route labels measure which worker was needed; they do not certify the scope or final answer. |
| Data | C verified a result on 11 of 12 Data attempts. A separate five-case live probe with two eligible tool choices scored 5/5 for the model selector and 1/5 for choosing the first eligible tool. The probe cost $0.000399. It measures operation choice under controlled input. |
| Research | Exact reference-span coverage reached 100% in both arms on the 15 turns where both produced a trace with labeled spans. Across each arm's full set of eligible traces, B reached 97.50% over 20 and C reached 90.38% over 26. The difference comes from the additional turns that routing sent to Research. |
| Scheduling | The instrumented parallel task overlapped and the dependent task reviewed Data before starting Research. A separate local test measures scheduling under fixed load and timeout conditions. |
| Latency and spend | B median/p95 were 0.16/16.35 s with 69 provider calls and $0.23536 in new list-rate usage. C measured 5.47/18.20 s with 157 calls and $0.44984. These values include warm cache effects and measured execution in a local service. |

#### Repairs and final acceptance

The 30-pair targeted retest checked whether same-basis comparisons preserved the prior-year revenue base, restated segment figures survived an intervening topic, and annual disclosures supported a bounded answer. In C, the latest recorded segment comparison returned the correct $1,668 million difference. The growth follow-up delivered all three required annual rates. The market-share follow-up refused to treat a two-company sum as an industry denominator. A later repair recovered a missing Data assignment on a mixed request, and the next trace delivered the verified amount and a sourced margin explanation. It still omitted the requested direction of gross-profit dollars.

All 60 targeted outcomes use the original rubric. The five scores use 26 answerable turns per arm. The older C column uses the exact same 30 selected cases from the initial comparison.

| Metric | Earlier C on these cases | Targeted B | Targeted C |
| --- | ---: | ---: | ---: |
| Completeness | 80.77 | 99.23 | 99.23 |
| Truthfulness | 83.85 | 98.46 | 98.46 |
| Evidence faithfulness | 87.69 | 99.23 | 99.23 |
| Relevance | 66.92 | 86.92 | 90.77 |
| Clarity | 83.08 | 91.54 | 95.38 |
| Strict pass | 21/30 | 27/30 | 29/30 |
| Required numbers correct | 2/7 | 5/7 | 7/7 |
| Median / p95 latency | — | 1.32 s / 27.07 s | 3.28 s / 34.33 s |
| New API cost at list rates | — | $0.13950 | $0.20520 |

The targeted cohort concentrates on observed failure families. The results measure how those cases respond to the changes. An independent holdout and the planned full rerun remain the acceptance tests.

In the targeted retest, final-context coverage again reached 100% in both arms on all 12 shared eligible Research traces. In the initial run, two same-basis segment follow-ups took a source-verified shortcut in B and entered Research with consolidated scope in C. C recovered only half of the segment reference spans on one and none on the other. The shared-trace results point to routing and scope as the investigation priority. Separate experiments measure reranker behavior and the whole-answer rubric measures answer quality.

An earlier acceptance attempt stopped after 7 of 63 planned turns in B and 6 of 63 in C following two provider errors. Its attempts and unsettled reservations remain in that run's record and the shared budget ledger.

After the interruption, a saved mixed-turn replay used the original plan, context and research draft. The verified FY2026 and FY2025 values from the same filing established that gross-profit dollars increased. The saved management explanation still supported the decline in margin. The replay used one Data read and zero provider calls. A PostgreSQL-backed conversation checked the same contract for a different issuer and metric.

#### Completed matched B/C run

On December 9, the revised runtime completed all 63 planned turns in each arm. Both arms used the same source snapshot, memory policy, retrieval configuration and rubric. The review reused 62 of 126 prior verdicts only where the answer, outcome, cutoff and cited evidence matched. The five dimensions use all 50 answerable turns in each arm, including zero credit for an unnecessary clarification.

| Metric | B · Single agent with tools | C · Supervisor |
| --- | ---: | ---: |
| Completeness | 99.20 | 97.20 |
| Truthfulness | 98.80 | 96.40 |
| Evidence faithfulness | 99.20 | 97.20 |
| Relevance | 86.40 | 89.20 |
| Clarity | 89.60 | 91.20 |
| Strict passes | 61/63 | 60/63 |
| Required numeric checks | 22/24 | 24/24 |
| Median / p95 latency | 0.63 s / 15.07 s | 1.95 s / 14.60 s |
| New API cost at list rates | $0.25392 | $0.29079 |

Supervisor matched the expected route in 63/63 cases, including 12 Data assignments. Data returned a verified value in 11. The remaining task correctly withheld an amount before its reporting date. Both observed dependent schedules waited for the Data receipt. On the 16 requests where both arms produced comparable Research traces, both covered 100% of exact reference spans in the final context. Across each arm's eligible traces, B was 97.62% over 21 and C was 98.25% over 19. No future or invalid citations were found in either arm.

C improved relevance and required numerics, and B kept higher completeness and one more strict pass. The three strict misses in C were an unnecessary clarification over a prior product, a missing operating-income bridge, and an incomplete explanation of the cloud segment's composition. The source review also found a secondary overstatement about which product contributed to an aggregate inventory reversal. The observed cost includes cache reuse. B logged 73 provider calls and 710,023 prompt tokens on recorded DeepSeek calls. C logged 94 provider calls and 815,708 prompt tokens. [Per-turn scores and runtime fingerprints](../reports/public/financial-model-supervisor.json).

#### Independent holdout and release decision

The same runtime, corpus, facts and scoring policy were used on six frozen holdout requests that were not used for tuning. The answer rubric covers all four answerable requests. Strict delivery also covers the missing-issuer and unsupported market-price requests.

| Metric | B | C |
| --- | ---: | ---: |
| Completeness / truthfulness | 75 / 70 | 90 / 100 |
| Evidence faithfulness | 75 | 100 |
| Relevance / clarity | 55 / 60 | 85 / 90 |
| Strict passes / required numbers | 3/6 · 2/5 | 5/6 · 5/5 |
| Median / p95 latency | 6.76 s / 12.59 s | 2.72 s / 10.56 s |
| New API cost at list rates | $0.04982 | $0.03284 |

C dispatched all four required Data tasks, verified all four receipts, and routed both boundary questions appropriately. The independent disclosure and cash flow retrieval overlapped. The dependent explanation started after the Data receipt. The strict miss delivered the correct change from a negative gross-profit base and left the suitability of percentage growth implicit. B had one planning failure, missed a numeric tolerance and asked for a pricing method outside the application's scope.

The reviewed C runs passed the five-dimension threshold, delivered all required numerical checks and had no material financial or scope errors. Findings are bounded to this corpus and the small holdout. The optional Supervisor entry preserves the existing serving default. Full-run plus holdout API usage cost $0.62738 at list rates. All experiment phases settled $1.92913 in total, with $0.04629 held from the interrupted runs, under the $3 authorization. [Run receipts](../reports/public/financial-model-supervisor.json).

### Offline Supervisor planning replay

Thirteen selected turns from the 63-pair release exercise prior-evidence follow-ups, Research cache reuse, direct Data work and two mixed requests. The replay supplies the archived conversation prefix, reads the original filing evidence from local PostgreSQL, and replays the recorded Research output only where the executed plan matches. The two chained follow-ups use the newly verified preceding result. The Research cache starts warm. There were zero new provider calls.

| Measure on the 13 selected turns | Release C trace | Optimized replay |
| --- | ---: | ---: |
| Recorded planning calls required | 10 | 2 |
| Turns delivered directly with verified historical evidence | 2/13 | 4/13 |
| Turns delivered directly from verified Data tools | 3/13 | 3/13 |
| Mixed requests with both workers and all required numbers correct | 2/2 · 3/3 | 2/2 · 3/3 |
| Mixed requests passing the full rubric | 1/2 | 1/2 |

Four historical-evidence turns and two Research-plan cache hits account for eight skipped planning calls. Those eight old calls logged 53,348 input and output tokens. Both uncached Research examples invoked Supervisor planning once. In the Google Cloud chain, recalculating the margin from the cited comparative table gives 9.56 percentage points. The next answer cites the management explanation, includes the segment definition, and makes clear that the filing does not quantify AI's share. Its answer and cited spans match the archived B verdict that passed the same rubric. The saved AMD operating-income plan still returns the correct value. Its archived Research draft is broader and scored 3/5 for relevance versus 4/5 for the release C draft. The mixed-company net-income draft still leaves the direction of AMD's operating-income change implicit. These are targeted replay results. New generation, live latency and full-cohort cache hit rates require a fresh benchmark.

### Live planning pilot interruption

The pilot scheduled seven pairs across cold planning, a cached Research plan, a three-turn evidence-reuse dialogue, and two mixed requests. Both arms used the same published filings, PostgreSQL facts, retrieval settings, and five-dimension rubric. Local caches were isolated per arm. One cold pair completed before repeated failures in the provider's generation stage.

| Completed cold pair · AMD FY2025 operating income | Release Supervisor | Optimized Supervisor |
| --- | ---: | ---: |
| Required value | Correct · USD 3,694 million | Correct · USD 3,694 million |
| Completeness / truthfulness / faithfulness | 5 / 5 / 5 | 5 / 5 / 5 |
| Relevance / clarity | 4 / 4 | 3 / 4 |
| Planning calls | 1 | 1 |
| DeepSeek input / output tokens | 30,445 / 1,028 | 30,382 / 1,217 |
| End-to-end response time | 7.83 s | 8.62 s |

The optimized cold answer added unrequested segment, expense and filing-version details. Both arms ran the same planning path on this cold request. The warm Research trial skipped planning and reached generation. It produced no usable answer because the generation requests returned an HTTP error or lacked billable usage. The first history turn returned HTTP 503. A separate mixed turn retained a request in progress past the 180-second request deadline and was interrupted while reading the provider body. These attempts remain visible in the run audit.

The pilot recorded $0.02094 settled and $0.08779 reserved for unresolved requests under the $0.195 hard cap. The live quality and latency comparison requires the remaining pairs, and the 63-turn rerun is pending. The interruption also identified a cleanup error when a worker exited before setting its result. The coordinator now preserves the original interruption and releases only unused answer headroom.

### Live planning pilot recovery

A minimal DeepSeek generation returned a valid answer and usage receipt. The pilot continued under its original $0.195 scope and carried forward the completed cold pair. Six pairs delivered answers in both arms. The released arm's final Google Cloud follow-up was blocked by a budget reservation. The optimized arm delivered all seven planned answers. Source review used the same frozen rubric and numeric tolerances.

| Measure on six pairs with answers from both arms | Release Supervisor | Optimized Supervisor |
| --- | ---: | ---: |
| Completeness / relevance | 96.67 / 73.33 | 96.67 / 73.33 |
| Truthfulness / evidence faithfulness | 96.67 / 100.00 | 90.00 / 93.33 |
| Clarity | 83.33 | 83.33 |
| Strict passes / required numeric checks | 4/6 · 5/6 | 4/6 · 6/6 |
| Planning provider calls | 3 | 1 |
| DeepSeek input / output tokens | 149,360 / 5,122 | 93,102 / 2,765 |
| Median end-to-end latency | 5.69 s | 2.20 s |

On the warm AMD operating-income request, planning calls fell from one to zero, and end-to-end latency fell from 6.87 s to 2.05 s. Both arms scored 5/5 for completeness and 4/5 for relevance. The optimized arm used the existing Research plan and rerank grades. The release arm generated a Supervisor plan and called rerank, so the latency difference includes both effects. The optimized Google Cloud follow-ups reused verified sources with zero provider calls. They calculated the 9.56 percentage-point change and explained the limits of attributing it to AI.

Both mixed requests used identical retrieval plans, evidence and answer prompts across arms. The optimized NVDA answer incorrectly attached a 2.6 percentage-point gross-margin effect to the product transition and H20 charge. The cited filing attributes it to inventory-related provisions net of releases. Both arms omitted the direction of AMD consolidated operating income in the net-income bridge. The Data worker returned all three required amounts correctly. The answer-generation error and the missed bridge failed the pilot quality gate, so the 63-turn run remains pending.

The final batch ledger recorded $0.08221 settled and $0.08779 in retained reservations. The recovery added no unresolved reservations.

### Offline mixed explanation repair

Two saved optimized answers were replayed with the same verified Data receipts, same retrieved filing evidence, and fixed historical model responses. In the NVDA case, the previous join split a sentence at semicolons and withheld the uncited provisions and releases. The remaining phrase referred to “both” and appeared to assign the 2.6 percentage-point effect to two different drivers. The new join retains quantified attribution only when a self-contained quotation matches the eligible evidence. This replay withholds the optional 2.6 figure and retains the sourced primary drivers, gross profit, and margin comparison. An explicit request for the quantified attribution would remain partial when verification fails.

The AMD consolidated income statement already showed the operating-income increase. Join verified the current net-income amount against the Data receipt and recovered the missing direction from the same table's annual operating-income columns. The existing cited tax explanation and the separate NVDA explanation were retained. No additional retrieval, paid generation, or paid judging ran. The fixed old coverage verdict was replayed for the second turn.

| Frozen rubric on the two saved optimized answers | Before | After |
| --- | ---: | ---: |
| Completeness | 90 | 100 |
| Truthfulness | 70 | 100 |
| Evidence faithfulness | 80 | 100 |
| Relevance | 70 | 70 |
| Clarity | 80 | 90 |
| Strict passes / required numeric checks | 0/2 · 3/3 | 2/2 · 3/3 |

These scores measure the repaired output on the recorded drafts. Fresh generation must still demonstrate that it follows the new prompt and delivers the same required explanation. With matched planner and retrieval caches, two fresh optimized turns are estimated at $0.012–$0.025, with a $0.05 batch ceiling allowing for per-call reservations and a possible repair.

### Live mixed explanation retest

Both repaired mixed requests passed the original reference checks against fresh optimized Supervisor answers. A provider-free preflight verified that both requests would use the same cached plans, embeddings, reranker grades and exact evidence as the pilot. Each real request made one answer-generation call. There were no new planner, reranker, embedding, or coverage calls.

| Request | Original rubric scores | Fresh scores | End-to-end latency | New usage |
| --- | --- | --- | ---: | ---: |
| NVDA FY2026 gross profit and explanation | 5 / 2 / 3 / 4 / 4 | 5 / 5 / 5 / 4 / 4 | 2.91 s | $0.00536 |
| AMD and NVDA FY2025 net income and drivers | 4 / 5 / 5 / 3 / 4 | 5 / 5 / 5 / 3 / 4 | 4.12 s | $0.00627 |

Scores are completeness, truthfulness, evidence faithfulness, relevance and clarity, in that order. In the first request, join rejected one optional numerical attribution that lacked the prescribed standalone quotation. The answer still conveyed the two main reported drivers. In the second request, the draft explained AMD's operating-income increase and tax reversal, and join added a supported comparative direction already present in the draft. Both final answers passed strictly and got all three required figures right. The duplicate comparison and extra expense detail remain presentation issues. Total new usage was $0.01164 under the $0.05 cap, with no unresolved reservations.

### Full rerun after the mixed explanation retest

The optimized Supervisor covered all 63 frozen cases. The run carried forward the two fresh mixed retest answers and submitted the other 61 turns under a separate $0.195 batch ceiling. It used the same filing publication, 528 financial facts, retrieval profile and rubric. Cited answers and eligible evidence matched exactly before inheriting a prior rubric verdict. The remaining answers were reviewed offline. Each rubric dimension divides by the original 50 answerable turns, including failed deliveries.

| Measure | Frozen released Supervisor | Optimized Supervisor |
| --- | ---: | ---: |
| Completeness / truthfulness | 97.20 / 96.40 | 92.00 / 90.80 |
| Evidence faithfulness | 97.20 | 91.60 |
| Relevance / clarity | 89.20 / 91.20 | 82.80 / 84.40 |
| Strict passes / required numeric checks | 60/63 · 24/24 | 56/63 · 21/24 |
| Planning provider calls / all provider calls | 26 / 94 | 8 / 52 |
| DeepSeek input / output tokens | 815,708 / 38,395 | 519,552 / 20,822 |
| Median / p95 end-to-end latency | 1.95 s / 14.60 s | 0.13 s / 14.01 s |
| List-rate usage across 63 recorded turns | $0.29079 | $0.18086 |

New full-batch usage was $0.16922, and the two carried-forward answers cost $0.01164 in their separate batch. Neither created unresolved reservations. Five turns were refused by monetary reservation checks under the batch ceiling. The new Planner also rejected one cross-company history follow-up. Another answer placed an aggregate inventory release under a specific product when the filing did not support that attribution. The two strict recoveries were the Google Cloud attribution explanation and the AMD/NVDA net-income explanation. The concrete improvements in the targeted mixed answers survived; the full run has more failed deliveries and lower rubric scores than the release.

Latency and usage depend on the warmed local caches and the chosen spending policy. Restricting to the 57 turns with no technical failure in the optimized run changes the paired median/p95 to 1.81/14.60 s for the released Supervisor and 0.13/14.47 s for the optimized Supervisor. The end-to-end score comparison keeps the six technical failures and their missing requirements in the original denominators.

### Full-run regression analysis and offline replay

Four of the six technical failures were in the 50-turn answer rubric. The other two were boundary turns graded by strict delivery. Keeping all failures in the official scores and comparing the same 46 technically delivered answerable turns isolates the effect of delivery.

| Rubric dimension | All 50 answerable turns, released → optimized | Same 46 delivered turns, released → optimized |
| --- | ---: | ---: |
| Completeness | 97.20 → 92.00 | 99.13 → 100.00 |
| Truthfulness | 96.40 → 90.80 | 98.70 → 98.70 |
| Evidence faithfulness | 97.20 → 91.60 | 99.57 → 99.57 |
| Relevance | 89.20 → 82.80 | 91.30 → 90.00 |
| Clarity | 91.20 → 84.40 | 93.04 → 91.74 |

Assigning zero to the four technical failures removes 5.2–6.0 points per dimension from the released scores before changes to the other answers. The same-turn comparison still shows a 1.30-point drop each in relevance and clarity. The responses to some narrow questions include extra financial details or repeat the comparison. Three required numeric checks went undelivered, two for inventory days and one for a net charge. The lower call and token totals from the full run include calls that were never submitted.

| Recorded failure | Cause | Offline result |
| --- | --- | --- |
| D02.T03 | With $0.03576 available, the planner's $0.01495 ceiling and the preferred $0.04 answer hold required $0.05495. | The same budget accepts the planning call in a local ledger simulation with a $0.01809 compact hold. Subsequent stages still face their own admission checks. The prior release also missed the requested answer. |
| D06.T01–T03 | With $0.02578 remaining, the first turn tried an optional Data selector and reserved $0.04287 total. Its failure left the next two turns without verified history. | The explicit change request selects an allowed Data tool locally. Replay delivers the annual inventory comparison, verifies 139.34 and 135.25 inventory days against the original rubric, and explains why annual figures cannot locate a quarterly turning point. |
| CTRL-ambiguous-issuer | The remaining $0.02578 could not cover planning plus the preferred hold. | The two eligible issuers remain distinct. The turn asks the user to pick one, using the prior periods and current unit. |
| D10.T02 | Both company tasks were present, but a layout requirement had no task ID. Strict coverage rejected the proposed plan. | The same saved model receipt passes validation after the layout requirement is linked to both existing tasks. A separate metric still requires evidence. Fresh delivery of the requested net charge remains unverified. |
| D10.T03 | Research cited the right passage but attached a company-wide release to an individual product. | Replaying the saved draft preserves the $4.5B H20 charge, identifies the $1.5B NVDA release as aggregate, keeps AMD's supported $360M reversal, and retains the boundary on future losses. |

Replay used the recorded receipts and local PostgreSQL. It spent $0 and produced no new 63-turn score. A focused retest can cover these seven turns using saved prefixes and eligible caches. The inventory sequence and ambiguity check made zero provider calls in replay. The three model-dependent turns are estimated at $0.04–$0.07 together, based on recorded costs of $0.0200 for the two-company comparison and $0.0177 for the attribution follow-up, a similar budget for the missing HBM answer, and cache variability. A $0.12 batch ceiling would allow per-call reservations while bounding the experiment. These figures estimate incremental retest cost, separate from the completed full run.

### Comparing the initial, released and optimized architectures

All four arms below use the same 63 case IDs, filing publication, retrieval profile, labels and rubric. The five answer scores use the same 50 answerable turns. The optimized run used a $0.195 batch cap, ran the previously expensive dialogues first and carried forward two live retests. The initial and released runs used larger shared two-arm caps of $1.85 and $1.35, respectively. The full results measure delivery in the conditions actually used. They cannot isolate the effect of the code from cache warmth, batch order or budget admission.

| Recorded arm | Completeness | Truthfulness | Evidence faithfulness | Relevance | Clarity | Strict pass | Required numbers |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Matched single agent with tools | 99.20 | 98.80 | 99.20 | 86.40 | 89.60 | 61/63 | 22/24 |
| Initial Supervisor | 90.00 | 91.20 | 93.60 | 79.20 | 87.60 | 54/63 | 19/24 |
| Released Supervisor | 97.20 | 96.40 | 97.20 | 89.20 | 91.20 | 60/63 | 24/24 |
| Optimized Supervisor, recorded full run | 92.00 | 90.80 | 91.60 | 82.80 | 84.40 | 56/63 | 21/24 |

The optimized run passed 12/12 of the independent probes in the 63-turn cohort, versus 11/12 for the release. Its development and clarification cases fell from 49/51 to 44/51. Two probes had already been used for the targeted repair, and the separate six-request holdout has no optimized run.

| Stage or outcome | Paired Trace evidence | Implication |
| --- | --- | --- |
| Supervisor and fallback | The released flow delegated a rejected Supervisor proposal to the existing validated Research planner. The optimization turned a rejected proposal into an invalid result when no verified assignment or cache entry existed. D10.T02 hit the new failure path. The release of D10.T03 demonstrates why the fallback can matter: an existing Planner recovered a valid Research plan after Supervisor rejection. | Retain the exact validated fast paths. Prototype a single budgeted Research fallback after a rejected proposal with no usable typed or cached plan. Keep source and scope validation mandatory and track the fallback rate separately. |
| Recall, ranking and final context | Both traces contain scoreable Research evidence for the same 16 turns. Candidate, Top 80 and shortlist exact-span macro coverage were each 96.88% in both runs, and the final context contained 100% of all labeled spans in both. The 16 exclude direct-tool and early-rejection routes. | There is no observed deterioration at these retrieval stages on the shared subset. Maintain the current retrieval setup during the next diagnosis. |
| Research generation | D05.T01 and D09.T01 used identical recorded generation messages, model name and parameters, yet the new outputs repeated or added details. S01.T12 kept the same source-span/text set, made a live planning call in both runs and added an unsolicited income bridge and segment amount. In D05.T02 the answer also conflated the filing disclosure date with fiscal period-end. In D10.T03 the final context already contained the required spans, and the draft still assigned an aggregate release to a product. | Score output scope and attribution independently of retrieval. Use scope-limited rendering for verified facts, preserve stated periods and citations, and compare changes to answer construction on fixed plans and evidence. |
| Mixed join | P05 used the same evidence. The new Research draft already stated the direction of operating income, and join added it again. Completeness rose from 4/5 to 5/5 while relevance fell from 4/5 to 3/5. | Join should add a verified explanation only when that deliverable is absent. Check duplication against work already delivered by either worker. |
| Cost and latency | On the same 57 turns without technical failure, observed planning calls fell 22 → 7, total provider calls 84 → 51 and settled list-rate usage $0.26327 → $0.17791. On the 22 turns in which both versions made provider calls, median latency fell 6.54 → 3.32 seconds. Strict delivery remained 21/22 in that subset. Among its 18 answerable turns, relevance fell 82.22 → 74.44 and clarity fell 85.56 → 81.11. | The efficiency gain persists after excluding early technical failures. The paired paid cohort still has a presentation regression. Cache and run conditions remain part of the observed effect. |

The promotion decision should separately require quality parity with the released Supervisor and measure efficiency under a matched budget and cache regime. Test cold and warm paths in separate cohorts. Report technical delivery, strict passes, the original five scores, required numeric checks, critical attribution errors and paid-path latency. A separate capped-batch exercise can measure admission behavior without confounding the main architecture comparison.

### Bounded recovery and supplemental cohort

The Supervisor now uses the existing planner repair allowance for one ordinary Research planning attempt when a rejected proposal has neither a verified assignment nor a validated cached plan. This attempt has no nested repair. In an offline replay of the rejected NVIDIA/AMD loss-cap request, the archived valid Research receipt reinstated both issuer scopes. The first archived Research receipt, which still selected a filing outside the eligible periods, was rejected. Neither replay called a provider.

Mixed join now recognizes a cited operating-income change stated as two verified amounts from the comparable annual statement. The saved AMD/NVIDIA net-income draft retained both verified amounts, both management explanations and their citations. Join stopped appending its two duplicate direction statements. The fixed-draft replay cost $0.

The [supplemental cohort](../data/evaluation/supervisor_balance/README.md) adds 20 turns and preserves the archived benchmarks. It covers gross and net cash investment definitions, two-worker routing, dependency on a computed result, partial delivery at a disclosure boundary, and restoration of an earlier measure after a topic changes. Its 19 passages and 22 numeric checks passed the local-source audit and source identity checks against the published PostgreSQL catalog. Its independent acceptance labels await review.

### Cold matched pilot on two supplemental development turns

A fresh PostgreSQL conversation and empty application caches were used for each arm and turn. The two frozen comparators used the published source revision, and the candidate used the current worktree. All three read the same corpus and 528 versioned financial facts. The runner alternated arm order and saved remote prompt cache usage separately. Answer review used shuffled packets with actual text, sources and the frozen whole-answer rubric. A false partial system status remains visible even if the delivered answer passes substantive review.

| Arm | Completeness / truthfulness / evidence faithfulness | Relevance / clarity | Strict / required numbers | End-to-end median | DeepSeek input + output tokens | Recorded usage |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Single Agent with tools | 100 / 100 / 100 | 60 / 80 | 2/2 · 3/3 | 10.58 s | 82,000 | $0.02886 |
| Released Supervisor | 70 / 60 / 60 | 60 / 70 | 1/2 · 1/3 | 10.92 s | 84,324 | $0.02982 |
| Candidate Supervisor | 100 / 100 / 100 | 60 / 60 | 2/2 · 3/3 | 10.83 s | 90,266 | $0.03167 |

The cold pilot completed all six attempts for $0.09035 without unresolved billing. The independent Alphabet question routed to Data and Research in parallel in both Supervisor arms. The candidate delivered the consolidated cash-flow figure and the requested risks. A chain of quoted paragraphs weakened clarity. The single Agent also delivered both parts and included an unrequested year-over-year cash analysis.

On the Amazon cash-flow bridge, the candidate proposed the right typed function but used `free_cash_flow` for the intent while the route validator expected `fcf`. It fell back to Research, gave the two requested numbers, and reported as missing a separate management breakdown the user had not asked for. The released arm substituted reported net capital purchases for gross cash purchases and missed both required results. The candidate improved three dimensions over the released Supervisor in this small diagnostic and tied the single Agent on four dimensions. It remained lower on clarity. The sample does not establish a cohort-level advantage.

### Cash-purchase fact version and diagnostic replay

The alias now takes the deterministic route when the user explicitly supplies the registered cash-purchase basis. The replay identified a second gap: version 2 contained operating cash flow but lacked the corresponding Amazon gross cash purchases. Those filings use the broader `PaymentsToAcquireProductiveAssets` tag. The version 3 extractor admits it only from an explicit gross PP&E purchase row in the investing section of a cash-flow statement, under the normal annual context, currency and source checks.

The opt-in PostgreSQL backfill retained all 528 previous rows byte-for-byte and added nine verified purchase facts, for 537 total. The original rows and retrieval publication remained intact. Local replay now returns $32,878 million and $7,695 million with pinned operands. The $25,183 million fall reconciles the $23,637 million increase in operating cash flow and the $48,820 million increase in gross cash purchases. The source replay made no provider calls.

The two-turn candidate diagnostic regeneration reused each candidate's cold-run cache snapshot and used the expanded 537-fact version. It completed both answers, scored 2/2 on substantive strict delivery and returned all three required numbers. Amazon now ran Data before Research, with a validated bridge. Alphabet retained its independent parallel schedule and generated a shorter response. The diagnostic scores were 100 / 100 / 100 / 70 / 70 for completeness, truthfulness, faithfulness, relevance and clarity. Calls cost $0.02587 with no new unresolved reservations. These measurements use warmed application caches and a different fact version, so they remain separate from the cold comparison.

The regenerated Amazon response still added an unrequested second FCF calculation, and the Alphabet response lost its bullet line breaks in join. A further join change restricts alternate FCF calculations only when the request has pinned the gross cash proxy and does not ask for the issuer's reported basis. It keeps separate list items on separate lines. Offline replay of the regenerated drafts removed three alternate-basis sentences while retaining the investment explanation. It restored three list breaks and preserved Alphabet's key citations. No additional model call was needed for these two join checks. The larger matched run and holdout remain open.

### Matched chronological boundary evaluation

The cutoff and missing-metric dialogues each ran end to end in all three arms. Each arm began the dialogue with empty application caches, then kept its own chronological session and cache. All arms used the same 537-fact version and source publication. For the two archived runtimes, the evaluation selected that same fact version through their store version binding. The initial matched run attempted all 12 turns for $0.09690. Two runs failed to recognize the literal cutoff change. All three omitted the requested comparison conclusion after a successful metric clarification.

| Arm | Strict turns | Required numbers | Complete dialogues | Completeness / truth / faithfulness | Relevance / clarity | DeepSeek input + output | Median / p95 | Recorded usage |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Single Agent with tools | 2/4 | 3/4 | 0/2 | 60 / 66.7 / 66.7 | 46.7 / 53.3 | 82,103 | 5.64 / 8.57 s | $0.02921 |
| Released Supervisor | 2/4 | 3/4 | 0/2 | 60 / 66.7 / 66.7 | 40 / 53.3 | 88,763 | 6.48 / 8.60 s | $0.03132 |
| Candidate before bound follow-ups | 3/4 | 4/4 | 1/2 | 93.3 / 100 / 100 | 73.3 / 80 | 105,424 | 7.17 / 8.01 s | $0.03637 |
| Candidate after bound follow-ups, cold rerun | 4/4 | 4/4 | 2/2 | 100 / 100 / 100 | 86.7 / 93.3 | 26,853 | 0.90 / 7.14 s | $0.00945 |

Quality uses three answerable turns, including the failed cutoff deliveries. Clarification is a strict behavior check separate from the answer rubric. Application-cache conditions and facts were replayed in the candidate rerun. It used fresh service state and fresh first-turn outputs. Provider cache usage varied across runs and is reported in the private receipts. The four-turn nearest-rank p95 is the slowest observed turn. These are development results.

The bounded route binds only an unambiguous comparison whose source is known. An annual follow-up retains the previous cited issuer and metric and reads fresh Data facts under the newly effective cutoff. A metric confirmation must answer the current pending clarification and preserve the original two-issuer annual comparison. Mismatched dates, issuer changes, additional explanation requests or uncertain scopes remain with the planner. In the rerun, both follow-ups made zero provider calls. The opening filing-bound answer and actual clarification still used the existing model routes.

### Cash-basis restoration across three turns

All three arms started with empty application caches and used the same 537 facts and filing snapshot. The user first requested the gross cash-purchase proxy and a management explanation, then asked for the reported non-GAAP measure and the bridge, then returned to the original formula in USD billions. The frozen rubric and numeric tolerances were applied to each actual answer. The first matched run cost $0.11452.

| Arm | Strict answers | Numeric checks | Completeness / truth / faithfulness | Relevance / clarity | DeepSeek input + output | Median / p95 | Settled cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Single Agent with tools | 2/3 | 4/4 | 100 / 100 / 100 | 60 / 80 | 91,944 | 7.73 / 10.56 s | $0.03233 |
| Released Supervisor | 0/3 | 2/4 | 73.3 / 80 / 80 | 66.7 / 73.3 | 110,123 | 8.22 / 12.71 s | $0.03834 |
| Candidate before cash-basis repair | 1/3 | 4/4 | 93.3 / 100 / 100 | 73.3 / 73.3 | 128,449 | 10.28 / 11.08 s | $0.04385 |
| Candidate after repair, cold rerun | 3/3 | 4/4 | 100 / 93.3 / 100 | 80 / 80 | 75,953 | 7.64 / 9.82 s | $0.02615 |

The released Supervisor initially substituted net investment for the requested gross cash purchases. The initial candidate supplied the correct amounts but rejected an otherwise valid explanatory reply because its top-level limitations summary was absent. Defaulting the optional summary to empty lets the explanation reach the existing citation and coverage checks. The final follow-up now resolves the verified prior formula and scope, reads eligible facts again, and returns 7.695 USD billion in one sentence with both sources. It made zero provider calls.

The middle turn of the cold rerun delivered the reported 11,194 million USD, the prior proxy of 7,695 million USD, and the exact 3,499 million USD difference. It incorrectly said the previous calculation was unavailable and surfaced a false evidence gap. The planning trace had the correct prior issuer and formula but no authorized retained result. The validated plan treated that empty list as a missing calculation, and generation repeated the limitation even though the admitted cash-flow statement supported recalculating the proxy. The substantive strict score credits the delivered, cited bridge. The false status is visible separately as 2/3 exact outcome matches and a lower truthfulness score. Its extra financing detail also reduced relevance. This is a development dialogue with a fresh candidate rerun. The three-turn p95 is the slowest turn.

#### Replaying the false partial response

The archived plan for the middle cash-flow turn bound the prior issuer and formula. Its list of reusable results was empty. A planner limitation treated that empty list as a missing calculation, even though the context contained the issuer's FCF reconciliation and the cash-flow statement.

The Research answer node can now verify a narrow comparison against those two bases. It requires a prior explicit gross cash-purchase formula, the same issuer, an eligible annual filing, the full admitted definition and reconciliation, and matching source-verified operating cash flow and gross purchases. It recomputes the prior proxy from those facts. If the accounting basis or requested scope is uncertain, the model answer path remains available. A history-specific generation instruction distinguishes absent reusable results from absent operands.

The saved middle turn returned both required sections as supported. The output cited the issuer's 11,194 million USD, the recomputed 7,695 million USD proxy, and the 3,499 million USD difference from the net-purchase adjustment. Removing the complete reconciliation from the saved context disabled the shortcut. This answer-node replay used PostgreSQL and made zero provider calls. Planning and retrieval were reused from the trace, so this does not measure end-to-end savings or replace the recorded live score.

### Frozen 63-turn exact-receipt replay

The replay used the original 27 dialogue prefixes, the published index and 528 version-2 financial facts. Both frozen runtimes reproduced all 63 recorded answers, outcomes and evidence sets. The candidate used the same isolated warm cache snapshot and the exact saved provider responses for byte-equivalent message content and generation options. Archived responses were selected in predeclared source order, with nine exact request keys having separate archived responses. No HTTP requests were sent.

The initial candidate resolved 21 of 63 turns with eligible replay histories. In 14 cases, the first unavailable response was a generation request with an identical user payload and a changed system prompt. The inventory provision guidance had become global. Scoping it to the question and the plan's evidence objective restores the ordinary input while preserving the provision-specific instructions and the existing output checks. The candidate then resolved 49 turns. Nine remaining cases had the first missing receipt in their prefix, seven at answer generation, one at Supervisor planning and one at query embedding. Another five turns depend on a prefix with a missing response.

| Arm on the same 49 replay-qualified turns | Strict | Required numbers | Completeness | Truthfulness | Evidence faithfulness | Relevance | Clarity |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Frozen single Agent | 47/49 | 17/19 | 99.0 | 99.0 | 99.5 | 89.0 | 90.5 |
| Released Supervisor | 48/49 | 19/19 | 99.5 | 99.0 | 100 | 92.5 | 94.0 |
| Prior optimization | 45/49 | 17/19 | 95.0 | 94.5 | 95.0 | 88.5 | 88.5 |
| Scoped candidate replay | 49/49 | 19/19 | 100 | 99.5 | 100 | 93.5 | 93.5 |

The frozen expected outcomes designate 40 answerable turns out of these 49. One archived boundary review carried five scores. It counts in strict behavior only and is excluded from the answer rubric here. Answer grades are inherited only when the answer, terminal status, cutoff and cited evidence match an already reviewed result. The candidate's changed issuer clarification was manually checked against its prompt and the absence of any retrieval. The three inventory turns and that clarification recovered the previous budget-failed deliveries. The remaining 14 turns stay in the full cohort and require further evidence before it can be scored. This is a selected replay-qualified subset. It does not establish fresh quality, live latency or billed token savings.

The 14 remaining turns span nine complete dialogues. Previously recorded usage on those 14 turns was $0.11275 for the earlier optimization, $0.13453 for the release and $0.13964 for the single Agent. On the nine entire dialogues it was $0.15659, $0.19829 and $0.19257 respectively. These observations can size a bounded replay with fresh calls only for missing requests, preserving actual chronological state. A fresh cold independent comparison remains a separate experiment.

#### Remaining acceptance checks

The selective completion preflight verified the frozen code, rubric, labels, source and fact version. It schedules all 63 turns chronologically. Exact receipts remain the first choice. Fresh planning, embedding or generation can occur only on a cache miss within one of the nine affected dialogues. Simulated provider tests verified settlement, rejection before submission under a tight cap, and an immediate stop after unresolved billing. An interruption retains attempted turns and lists the remaining case IDs. Partial matrices do not receive a full-cohort grade. No live completion calls were made.

To match the release's 60 strict passes and 24 correct numbers on the frozen set, the candidate needs 11 of the remaining 14 strict behaviors and all five remaining numeric checks. The 14 contain ten answerable turns. For example, exceeding the single Agent on completeness, truthfulness or evidence faithfulness would each require at least 49 of 50 remaining rubric points in that dimension. These are remaining targets, not observed scores.

The independent run retains its separate cold-cache comparison. Its scorer includes provider-reported embedding tokens in total token counts and records cached prompt tokens separately. It tests the predeclared majority-quality requirement and the 20% resource margins for median and p95 latency and total tokens. Per-route results and paid-path timings are reported separately. The independent run remains unscored.

#### Held-out route-balance extension

The [extension](../data/evaluation/supervisor_balance/acceptance_extension/README.md) adds three Data turns, two Research turns and one mixed turn. It checks fiscal-year identity across issuers, a prior calculation restated in a requested unit, the difference between backlog and deferred revenue, supply and demand scenarios, and the independent delivery of a filed amount and its accounting policy context. The original nine acceptance turns and their manifest remain intact.

The combined 15 turns include 13 answerable cases, with 4 Data, 4 Research and 5 mixed, and two insufficiency behavior checks. The new cases add six numeric checks and ten source pins. Scores are available only after the held-out run. Any pooled report first verifies matching rubric, code, filing publication, fact version, configuration and cache regime, then reports both cohorts and the three route denominators separately.

#### Local catalog overhead on frozen replay

Four sequential warm-cache replay processes ran with the same 63-turn schedule, published database and exact saved model requests. The 49 turns without a missing request or upstream prefix were compared. Provider time is excluded, and the 14 other turns retain their original status for the completion run.

| Arm | Catalog SQL reads | Catalog read and build total | Local p50 | Local p95 |
| --- | ---: | ---: | ---: | ---: |
| Frozen single Agent | 96 | 75.47 ms | 48.15 ms | 153.39 ms |
| Released Supervisor | 112 | 75.69 ms | 41.03 ms | 146.54 ms |
| Candidate before reuse | 110 | 81.86 ms | 40.21 ms | 140.27 ms |
| Candidate with request-local reuse | 48 | 52.13 ms | 34.96 ms | 136.35 ms |

Before the change, separate reads reconstructed the same filing and company metadata for Supervisor, Research and citation validation in a turn. The store now reuses the result for the same request control. A separate store or request control reads fresh metadata. Administrative callers without a request still read directly. Publishing a new document or changing company metadata through the same store invalidates its cached view.

The candidate saved 62 physical catalog reads. The before-and-after traces agree on plans, answer text, terminal states, cutoff, citations and exact provider request keys, including the first unmatched request. The corpus score and outstanding turns are unchanged. These are one-pass local timings on replay, so small latency differences include environment variance. Live token counts and latency still require the separate acceptance run.

#### Model request footprint of the replay-qualified turns

In the same warm-cache replay subset of 49 turns, the single Agent entered 22 model calls with 279,284 tokens in the matched archived receipts. The published Supervisor entered 17 calls with 213,785 archived tokens. The candidate entered 13 calls with 166,259 archived tokens. Twelve of the candidate's calls were answer generation and one selected presentation rows. The other arms entered answer generation 19 and 14 times respectively.

These are provider-reported input and output counts from the matched historical responses the replay selected. They exclude stages resolved from application caches and requests without a matching receipt. The replay incurred zero new tokens and costs. A fully live, route-balanced comparison still determines the production token and latency gates.

The paired sensitivity analysis resampled complete dialogue groups among the 40 answerable replay-qualified turns. Against the single Agent, candidate relevance improved by 4.5 points across the subset, with nine better and three worse turns. Clarity improved by 3.0 points, with seven better and one worse. Each of the other three mean gains was at most one point. Their 95% dialogue-resampling intervals included zero. The paired relevance and clarity intervals against the released Supervisor also included zero. These calculations describe the fixed replay subset and do not support extrapolation to future questions.

#### Local conversation concurrency

The workload uses the 18 original dialogues whose entire prefixes could be replayed exactly with saved responses. It includes 30 turns across Data, Research, reuse and clarification paths. The nine dialogues requiring fresh responses were excluded as whole prefixes. The replay matrix ran each architecture three times at each of two concurrency levels, for 540 turns in total. Each run started with the same warm application cache, isolated PostgreSQL sessions and zero provider requests. Per-turn answer and evidence hashes matched each arm's frozen reference. No session read user turns from another dialogue.

| Arm | One active dialogue, turns/s | One active dialogue, p95 | Two active dialogues, turns/s | Two active dialogues, p95 |
| --- | ---: | ---: | ---: | ---: |
| Frozen single Agent | 13.40 | 132.76 ms | 22.78 | 138.71 ms |
| Released Supervisor | 14.49 | 123.91 ms | 22.69 | 145.90 ms |
| Candidate | 16.63 | 114.80 ms | 29.11 | 135.80 ms |

Throughput includes the native conversation coordinator, PostgreSQL and trace persistence. The table reports medians across three runs, including the median of per-run p95 values. Local p95 excludes provider time and HTTP queueing. This workload had no mixed Data-plus-Research routes, so these numbers cover multi-session warm-path overhead and isolation. Mixed-worker concurrency under live traffic still needs its separate acceptance measurement.

### Completed 63-turn comparison after selective live replay

The candidate reran all 63 scheduled turns in chronological dialogue order. Exact archived responses and application caches remained eligible. Only ten turns needed new requests. The completed matrix has no missing or technically failed turns. It used the original 528 annual facts, source publication and rubric. The two controls are the frozen single Agent and released Supervisor outputs. Fifty answerable turns contribute to the five rubric scores. All 63 turns enter strict behavior and all 24 required numeric checks stay in their original denominator.

| Arm | Completeness | Truthfulness | Evidence faithfulness | Relevance | Clarity | Strict delivery | Required numbers |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Frozen single Agent | 99.2 | 98.8 | 99.2 | 86.4 | 89.6 | 61/63 | 22/24 |
| Released Supervisor | 97.2 | 96.4 | 97.2 | 89.2 | 91.2 | 60/63 | 24/24 |
| Prior optimization | 92.0 | 90.8 | 91.6 | 82.8 | 84.4 | 56/63 | 21/24 |
| Candidate with selective replay | 99.2 | 98.4 | 99.2 | 88.8 | 90.4 | 62/63 | 24/24 |

Fifty-two prior verdicts matched on terminal outcome, cutoff, response text and cited evidence. The other 11 were manually reviewed with the same rubric and actual source context. No paid judge was used. Relative to the single Agent, the candidate improved two dimensions, tied two and scored 0.4 points lower in truthfulness. Relative to the released Supervisor, it improved three dimensions and scored 0.4 points lower in relevance and 0.8 lower in clarity.

| Finding | Trace evidence |
| --- | --- |
| D02.T03 was the candidate's only strict failure | The FY2026 Micron passage states that HBM3E 12-high made up the majority of Micron's HBM shipments. The answer quoted this finding but opened and closed with an inability to determine the result. It introduced a cross-company ranking requirement outside the inherited scope. The failure is at generation, after the necessary evidence was admitted. |
| D09.T02 answered the boundary but expanded the scope | The Planner promoted the prior three-year concentration question into a new deliverable. Research repeated the historical percentages alongside the current answer about purchase path and final use. |
| P05 recovered its required explanation and became harder to scan | The candidate stated AMD's operating-income bridge and the tax change and delivered both net income amounts. The plan had two appropriate explanatory needs. The draft listed detailed financing and operating costs beyond the main drivers, which lowered its presentation scores. |
| D10.T02 and D10.T03 recovered the cross-company sequence | The first turn supplied AMD's 800 million initial charge, 360 million reversal and 440 million net amount while keeping NVIDIA's 4,500 million H20 charge separate. The next turn did not use those charges as a future loss cap. Supervisor planning first selected an unavailable report year. The bounded Research fallback recovered an eligible plan and made it the costliest turn of the batch. |

The shared ledger settled 18 DeepSeek calls and three Voyage embedding calls at **$0.08070420** in new peak-list usage, with **$0 unresolved** and a **$0.19** hard cap. The provider counters recorded 239,797 new DeepSeek tokens and 135 new Voyage tokens. Generation accounted for $0.05097, reranking $0.02136, planning $0.00837 and embeddings $0.00000270. Rates are the configured ledger rates used for actual response usage. Provider invoice discounts are outside this measurement.

The frozen-set delivery and numeric checks now meet the released Supervisor's thresholds. The candidate still improves fewer than half the answer dimensions over the single Agent on this matrix. This is a receipt-assisted comparison, so the new usage and elapsed time cannot serve as a fully live token or latency comparison. The independent suite was not run in this batch.

#### Results by expected worker route

The route split uses the original labels and the same 50 answerable turns. All 63 turns count toward strict delivery. The route is the label for the request, so a request stays in its original group when a workflow sends it to a different worker.

| Expected route | Turns, answerable | Strict delivery, single / released / candidate | Candidate scores in rubric order | Candidate change versus single | Candidate change versus released |
| --- | ---: | ---: | --- | --- | --- |
| Research | 52, 40 | 50/52 · 50/52 · 51/52 | 99 / 98 / 99 / 87.5 / 89.5 | 0 / −0.5 / 0 / −1.5 / −1.5 | +2 / +2.5 / +2.5 / +0.5 / 0 |
| Data | 9, 8 | 9/9 · 9/9 · 9/9 | 100 / 100 / 100 / 100 / 100 | 0 / 0 / 0 / +20 / +15 | 0 / 0 / 0 / 0 / 0 |
| Data and Research | 2, 2 | 2/2 · 1/2 · 2/2 | 100 / 100 / 100 / 70 / 70 | 0 / 0 / 0 / +10 / −10 | +10 / 0 / 0 / −20 / −20 |

The candidate recovered two required numbers in the Research group relative to the single Agent. The Data group explains the largest gain in relevance and clarity, while pure Research trails the single Agent on those dimensions. The mixed answers deliver the required numbers and recover a strict pass from the released Supervisor, but their relevance and clarity score 70. Both mixed cases are serial. The frozen set therefore offers no matched live evidence about independent worker parallelism. The 10 turns with new provider calls consist of eight Research and two mixed turns.

Earlier matched development runs give narrower efficiency evidence. The post-repair boundary rerun used 26,853 DeepSeek tokens versus 82,103 for the single Agent, with p95 of 7.14 versus 8.57 seconds over four turns. The three-turn cash-basis rerun used 75,953 versus 91,944 DeepSeek tokens, with p95 of 9.82 versus 10.56 seconds. These timings and token counts apply to those configurations and dialogues. A matched live comparison for the current candidate still needs all three route strata and the complete token definition.

### Offline follow-up scope regression

A paired 63-turn replay used the completed batch as the first exact-receipt source, with the new follow-up rules enabled in one arm and disabled in the control. Both arms used local PostgreSQL and blocked provider requests. The control reproduced 60 complete turns. The candidate reproduced 56, all identical in response text, evidence and outcome to the completed batch. Two embedding-cache misses affected both arms and interrupted the D02 and D10 chains. Three earlier source-bound comparison or basis controls kept the same delivery rules.

| Turn | Verified change | Open check |
| --- | --- | --- |
| D02.T03 | The archived payload binds Micron FY2026 and cites the sentence that HBM3E 12-high represented the majority of its HBM shipments. The new generation request directs the model to decide within that scope and report only gaps that could change the result. | Requires a real answer on the cited evidence. The chronological replay could not recover the previously purchased query vector. |
| D05.T02–T03 | The same guidance applies to a question about actual supply. The archived evidence only supports management's expectation of supply constraints. The cutoff-only next turn still gave the same filing-eligibility result under the offline path. | A new answer must preserve the distinction between expected and actual shortage. The next turn must be checked with the resulting prefix. |
| D09.T02–T03 | Supervisor removed one history-only delivery need while retaining the original tasks, query text and issuer scope. The draft with the additional section failed the new structural check. | Need assignment changes the rerank input. Retest the evidence selection and check the next turn's boundary answer against the new prefix. |

No new end-to-end rubric grades were assigned. An incremental retest can use D02, D05 and D09 with their complete prefixes and the frozen rubric. Based on the archived generation and rerank usage, allow approximately **$0.03–$0.06** in new usage, including a potential follow-up replan. This is an estimate and excludes a paid judge. The full 63-turn scores above remain the latest measured quality results.

### Offline mixed ownership regression

The prior join rule removed an entire cited sentence when any number equaled a Data value. The revised rule suppresses stand-alone restatements of the same metric and unit after checking citations. It preserves other metrics, currencies, compound disclosures and annual comparisons. Independent disclosure tasks do not inherit the comparative bridge for a Data lookup.

The 63-turn PostgreSQL replay qualified the same 56 exact-receipt turns as the preceding follow-up replay. All 56 retained the same evidence and outcome. Fifty-five retained identical text, including P04. The only changed response, P05, keeps both original Data receipts and citation IDs. It restores two net-income comparisons verified against the same annual statements. AMD moved from 1,641 to 4,335 and NVIDIA from 29,760 to 72,880, all in USD millions. The response grew from 1,289 to 1,409 characters. This repairs loss of comparative evidence and leaves concision open. Provider usage was zero. The fixed rubric has no new end-to-end score for this version.

### Nine-turn diagnostic preflight

The provider-free preflight selected the full D02, D05 and D09 dialogues from the frozen schedule. Four of nine turns reproduced their prior answer, cited evidence and outcome. D02.T03 first lacked a query embedding, D05.T02 first lacked a generation reply, and D09.T02 first lacked a rerank reply. D05.T03 and D09.T03 require the resulting conversation prefixes before their receipt match can be decided. The three dialogues retain the same publication, financial facts, original requests and rubric.

Simulation rejected a mismatched dialogue selection before any provider attempt. A second simulation saved two validated query vectors, restored them by exact request key and rejected a modified vector. It also stopped the run on unresolved provider billing and kept the six unattempted turns in the diagnostic denominator. The actual ledger received no provider attempts from these checks. Any eventual live retest is limited to the pending turns, and a failed prefix prevents further paid attempts within that dialogue. The prespecified estimate remains $0.03–$0.06 in new usage. The $0.09 ceiling used for preflight is a proposal.

### Nine-turn live diagnostic

The authorized retest completed D02, D05 and D09 in chronological order. Six replies matched their prior answer, cutoff, cited evidence and outcome. Three new replies were reviewed against the frozen rubric and actual evidence. All nine turns enter strict delivery, and eight answerable turns enter the five rubric scores. The ninth turn tests an evidence boundary. There were no technical failures or required numeric checks in this subset.

| Arm | Completeness | Truthfulness | Evidence faithfulness | Relevance | Clarity | Strict delivery |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Frozen single Agent | 100.0 | 100.0 | 100.0 | 80.0 | 85.0 | 9/9 |
| Released Supervisor | 87.5 | 85.0 | 85.0 | 72.5 | 77.5 | 8/9 |
| Previous candidate | 95.0 | 92.5 | 95.0 | 70.0 | 77.5 | 8/9 |
| Retested candidate | 97.5 | 87.5 | 90.0 | 70.0 | 75.0 | 7/9 |

D02.T03 correctly identifies the majority product in the body, with the same cited passage. The introduction still hedges and adds a cross-company comparison outside the request. D05.T02 starts with an affirmative reply to a question about an actual shortage, although the cited filing and the remainder of the answer support only an expectation. The date cutoff in D05.T03 stayed correct. D09.T02 runs one delivery need after the Supervisor drops the history-only need. The answer is 22% shorter, but still repeats three years of concentration figures inside the remaining section. D09.T03 returns the same cited boundary answer after the changed prefix.

New configured peak-list usage was **$0.02549296**, under the approved **$0.09** cap, with zero unresolved reservations. The three new answers and three rerank calls used **77,184 DeepSeek tokens**. One embedding request used **23 Voyage tokens**. D02.T03 completed in 3.03 seconds with exact planning and reranking receipts. D05.T02 took 1.87 seconds. D09.T02 took 8.83 seconds and used three new rerank batches. The rest reused prior answers or verified session evidence. This is a diagnostic replay with selective live calls. The change failed to improve strict delivery and does not establish a promotion result or a matched whole-system latency comparison.

### Controlled RAG entry and Supervisor ablation

The offline control ran the existing RAG graph and the Supervisor's Research-only execution path on D02.T03, D05.T02 and D09.T02, plus the archived complete RAG drafts for P04 and P05. The test pinned the accepted Planner receipt, ordered evidence, generation messages and model reply at the respective boundaries. The native graphs still ran plan and answer validation and formatted the final response. All **5/5** pairs matched on answer text, outcome and citation map and reproduced the corresponding archived draft. The native messages that would have been sent with the pin removed differed on all five turns. This identifies a prompt-input difference without attributing fresh model quality to the orchestration change alone.

| Enabled component | Recorded effect |
| --- | --- |
| Data/Research ownership split | The verified P04 assignment sends one numeric need to Data and one explanation need to Research. P05 assigns two needs to each. The Data outputs match their archived receipts. A scoped Research reply omits the numeric sections required by a full RAG plan, so it fails the full-plan answer validator. Likewise, the prior D09.T02 answer fails validation after its history-only need is removed. These are changed response contracts, with fresh generation quality unmeasured by this phase. |
| Scoped join, same two worker receipts | P04 and P05 remain answered and keep the requested Data amounts and main explanations. P05 removes a redundant range note while retaining each issuer's fiscal end date. P04 suppresses a cited secondary comparison of 2.6 versus 2.3 percentage points because the attribution appears as a paraphrase under the current strict quote check. The filing supports the aggregate percentages. The original question does not require that magnitude, so the main requested completeness and factual conclusions are preserved on these two drafts. |

All stages in this experiment made zero provider calls. Retrieval quality and new model responses remain outside the fixed-receipt comparison. The [Data Worker development set](../data/evaluation/supervisor_balance/data_worker_development/README.md) adds 16 turns with 9 Data, 4 mixed and 3 Research expectations. Its 19 filing blocks, 26 numeric criteria and 17 typed-tool checks passed offline against the pinned source and financial fact snapshot.

### Research prompt parity

Research-only generation now uses the ordinary RAG prompt regardless of the planning entry. A mixed Research worker keeps the scoped explanation prompt. Assignment validation rejects a Data proposal whose quoted need includes an explanation that the selected financial tool cannot deliver. The complete Research plan remains available.

The updated offline replay matched the native generation messages for all **5/5** paired cases under the fixed plan and evidence. Both archived mixed cases also kept their Data receipts, Research drafts and join outcomes. The regression suite checked both ordinary RAG prompt variants and a combined numeric and explanation need that could not be safely delegated. No provider calls were made.

The cold-cache comparison pairs the complete 16-turn Data Worker development set under the frozen Supervisor and the updated candidate. Each arm starts with clean application caches per dialogue and maintains its own chronological prefix. The approved batch cap was **$0.36**. The original estimate was **$0.203–$0.359**, with a midpoint of **$0.281**.

The launcher checks the two source fingerprints and the dataset, rubric and publication before starting. Each dialogue keeps separate application caches per arm and alternates which arm runs first. A simulation completed all 32 planned attempts across 26 dialogue executions. Separate simulations stopped on a broken prefix, an insufficient batch reserve and unresolved billing. Simulated results are excluded from financial answer review. Citation support is assessed separately from detecting unknown or post-cutoff inline citations.

#### Live 16-turn Data Worker development comparison

Both arms completed all 16 scheduled attempts across 13 dialogues. The comparison used the same DeepSeek Flash model, index, `annual-facts-v2` publication of 528 facts, retrieval settings, and answer rubric. Planner proposals, retrieved evidence and model replies were produced live. Provider prompt-cache hits were measured. Manual source review was used throughout, with zero paid Judge calls. The five answer scores use the 14 answerable turns per arm, including the baseline's failed turn at zero. Strict delivery uses all 16 turns. Numeric accuracy uses all 26 criteria, with omissions remaining in the denominator.

| Metric | Before | After |
| --- | ---: | ---: |
| Completeness | 90.0 | 87.1 |
| Truthfulness | 88.6 | 94.3 |
| Evidence faithfulness | 90.0 | 94.3 |
| Relevance | 75.7 | 77.1 |
| Clarity | 82.9 | 82.9 |
| Strict delivery | 12/16 | 9/16 |
| Required numbers correct | 23/26 | 21/26 |
| Fully supported / partial / unsupported citations | 11 / 4 / 1 | 10 / 6 / 0 |
| Recorded provider calls | 56 | 52 |
| Total provider tokens | 438,307 | 396,870 |
| Median / p95 turn time | 7.32 s / 12.69 s | 6.86 s / 12.55 s |
| Ledger cost | $0.15127488 | $0.13722388 |

| Expected route | Turns, answerable | Strict delivery | Numeric accuracy | Before rubric | After rubric | Median before / after |
| --- | ---: | ---: | ---: | --- | --- | ---: |
| Data | 9, 8 | 5/9 → 4/9 | 13/16 → 14/16 | 82.5 / 82.5 / 82.5 / 80.0 / 82.5 | 82.5 / 92.5 / 92.5 / 87.5 / 87.5 | 5.14 s / 2.61 s |
| Data and Research | 4, 4 | 4/4 → 3/4 | 9/9 → 6/9 | 100 / 95 / 100 / 75 / 85 | 95 / 95 / 95 / 70 / 85 | 8.65 s / 7.10 s |
| Research | 3, 2 | 3/3 → 2/3 | 1/1 → 1/1 | 100 / 100 / 100 / 60 / 80 | 90 / 100 / 100 / 50 / 60 | 8.24 s / 8.07 s |

Rubric values in the route table are in the order of the aggregate table. An equal-weight average across the three routes gives **94.2 / 92.5 / 94.2 / 71.7 / 82.5** before and **89.2 / 95.8 / 95.8 / 69.2 / 77.5** after. On the 13 jointly delivered answerable turns, truthfulness is **95.4 → 93.8** and faithfulness is **96.9 → 93.8**. The full-denominator gains on these two metrics depend on recovering an answer for D43.T01, whose baseline received zero. With 16 attempts per arm, the nearest-rank p95 equals the slowest observed turn.

| Trace | What changed or remained open |
| --- | --- |
| D41.T01 | The new Planner marked two needs as fully delegated even though `gross_margin` returns one rate per year. It specified FY2025 in the Research plan and sent an empty filing restriction to Data. Data correctly computed two rates, omitted the percentage-point change, and cited the FY2024 filing for the earlier rate. |
| D43.T01 | The baseline rejected the Planner output and its fallback. The candidate retrieved the correct amounts and computed Amazon minus Alphabet. It rendered a signed difference without stating that Alphabet was higher by $9.422 billion. |
| D44.T01 and D51.T02 | Both arms selected valid numbers from outside the requested filing. D51.T02 restored the formula, earlier turn and display unit but lost the requirement to take the FY2023 comparison column from the FY2024 filing. |
| D42.T02 | Both arms sent a negative-base comparability question to Research. The answers mislabel the absolute-base formula even though the typed `yoy` tool rejects a nonpositive denominator. |
| D45.T01 | Both arms used the same mixed generation prompt and the same key inventory note. The candidate supplied component balances and the main driver but omitted all three predeclared signed changes. The changes were absent from the draft before join. This criterion is stricter than a reading of the question that asks only for the largest contributor. |
| D52.T01 | Both models proposed delegating the inventory figure, but both supplied a free-text intent metric where the validator requires `inventory`. Research recovered the whole answer, with more detail than requested. The other three mixed turns used both workers, two serially and one in parallel. |
| D53.T01 | The correct cash flow reconciliation was present in the generated answer, with the SEC cash flow statement in context. The candidate reported a missing management explanation that the user had not requested and returned a false partial result. |

The ledger settled **$0.28849876** in new usage with **$0** unresolved. DeepSeek Supervisor planning used 16 calls in each arm and 111,959 versus 111,719 tokens. One baseline fallback added 5,724 planning tokens. Rerank used 159,925 versus 147,949 tokens and generation used 160,210 versus 136,813. The Data Worker span had a median duration of 3.9 ms in each arm, across seven and nine executions respectively. This span measures the local worker and excludes model planning and Research. Overall provider tokens fell 9.5% and median turn time fell 6.2%. Expected Research questions used 2.9% more tokens and had a slower tail in this small sample. Route changes and provider variation limit attribution of these differences to the Research prompt.

This development run does not meet the strict-delivery or relevance target, so the serving configuration was left unchanged. The first priority is passing and verifying typed deliverables at dispatch and join, including eligible filing identity, fact year, operation and requested answer shape. The second is keeping financial limits and requested evidence explicit in receipts, so the final answer can safely represent partial coverage. The existing Research path can continue to deliver supported explanations. An isolated replay with fixed plan and evidence can separate Research presentation effects from planner and reranker variation before a new comparison. No independent acceptance results are included here.

#### Offline replay of the Data delivery contract

Replayed all 16 turns from the latest Supervisor arm. The replay used the archived Planner replies, chronological prefixes, effective cutoffs, retrieved evidence, and Research replies. Data used read-only PostgreSQL access to the same `annual-facts-v2` publication. All worker routes, schedules and terminal statuses matched the saved run. No provider calls were made. The four changed answers were reviewed against the same rubric and source criteria, with the other 12 answers and verdicts preserved.

| Check | Saved live baseline | Offline contract replay |
| --- | ---: | ---: |
| Strict delivery | 9/16 | 13/16 |
| Required numbers correct | 21/26 | 23/26 |
| Fully supported citations | 10/16 | 13/16 |
| Completeness | 87.1 | 97.1 |
| Truthfulness | 94.3 | 98.6 |
| Evidence faithfulness | 94.3 | 98.6 |
| Relevance | 77.1 | 78.6 |
| Clarity | 82.9 | 87.1 |

The gross-margin request returned both rates and the **0.17 percentage-point** increase using the FY2025 10-K for both years. The inventory comparison used both columns of the named FY2024 filing. The FCF follow-up kept the prior filing while switching the fact-year target to its FY2023 comparative column. The issuer comparison explicitly named Alphabet as higher and delivered a positive **$9.422 billion** gap.

A follow-up replay reproduced all 16 answers, source document IDs, numeric operands and terminal outcomes after tightening per-need row verification. Read-only PostgreSQL supplied the same facts. Planner replies, admitted Research evidence and recorded Research outputs stayed fixed. Additional offline fixtures verified that a wrong metric, filing, accession or currency cannot substitute for a required row, and that an alternate lookup cannot replace an explicit calculation. The rubric totals above therefore carry over to this contract check.

The negative-base Research response, the three missing inventory-component deltas in a mixed explanation, and the false partial cash flow explanation retain their saved verdicts. The fixed-receipt exercise measures the financial handoff and delivery checks. Fresh planning and writing quality, independent acceptance and live resource comparisons require separate runs.

#### Offline replay of verified accounting explanations

Replayed the same 16 development turns against the completed Data-delivery baseline. Planner receipts, history, route, schedule, admitted evidence, and verified Data amounts matched. The Research branch used the admitted tables to replace three archived Writer responses. Thirteen answers and their existing verdicts were carried over unchanged. The same rubric was applied to the three changed answers. No provider calls were made.

| Check | Data contract baseline | Verified explanations |
| --- | ---: | ---: |
| Strict delivery | 13/16 | 16/16 |
| Required numbers correct | 23/26 | 26/26 |
| Fully supported citations | 13/16 | 14/16 |
| Completeness | 97.1 | 100.0 |
| Truthfulness | 98.6 | 98.6 |
| Evidence faithfulness | 98.6 | 98.6 |
| Relevance | 78.6 | 82.9 |
| Clarity | 87.1 | 90.0 |

The prior-year loss case explains the comparability boundary using the signed filed amounts. The inventory bridge contributes the three signed component changes and matches the separate Data receipt. The cash flow bridge checks that the displayed adjustments reconcile net income to operating cash and delivers the requested explanation without an artificial management-source gap. The one previously recorded material error was on a boundary turn outside the five-dimensional answer denominator. The new scoped answer resolves it.

The replaced Writer responses accounted for **38,423 historical tokens**. Current billed token and latency comparisons remain live measurements. On an additional historical roster of 63 turns, 21 traces contained the archived Supervisor scope, plan and evidence needed for a branch-entry audit. None of those 21 met the new predicates. The remaining 42 were outside that audit. Route-balanced relevance is **78.3**, with the two answerable Research turns exerting substantial influence. This development result leaves the independent comparison and promotion decision open.

A read-only preflight pinned the same current candidate for both independent splits, the frozen single Agent and released Supervisor, the published facts, and the rubric. The combined schedule has **15 turns per arm** and **45 attempts** across the three arms. The expected routes are four Data, five mixed, and six Research. All arms are scheduled under the same cold application-cache regime. The independent evaluation remains pending.

#### Offline replay of publication-bound lookups

Replayed the 16-turn matrix with and without the Supervisor's publication lookup, keeping independent dialogue prefixes. Two turns now use Data without entering Planner or Research. The other 14 retained their earlier answers, source scope and outcomes. The first changed turn returned the user-authorized FY2024 fallback of **115,877 million USD** under the earlier cutoff. The follow-up advanced the cutoff to the FY2025 filing date and returned the newly eligible **139,514 million USD**, with the same metric and a different filing identifier. Both agreed with the fixed references.

| Check | Verified explanation baseline | Publication lookup replay |
| --- | ---: | ---: |
| Strict delivery | 16/16 | 16/16 |
| Required numbers correct | 26/26 | 26/26 |
| Relevance | 82.9 | 88.6 |
| Equal-weight relevance across routes | 78.3 | 81.7 |
| Clarity | 90.0 | 92.9 |

Completeness, truthfulness and evidence faithfulness retained their prior scores. The former paths for the two changed turns recorded **seven model calls and 69,355 tokens**. Those are historical usage records. This replay was provider-free and did not measure new live latency or billing. The independent preflight was rebound to the revised candidate without running the held-out questions.

Cold development traces grouped by expected route and comparator give a **$0.27–$0.66** scenario range for the three-arm independent run, with a sum of route medians of **$0.46**. The available examples are sparse, and this estimate does not include a separate judge. It is a planning estimate for model and embedding usage on the 45 attempts.

#### Independent run safeguards

The matched launcher replayed the full 45-attempt schedule with simulated workers and a private ledger. It rotates execution order across arms, keeps each dialogue's chronological prefix intact, and uses a separate conversation and cold application cache per arm and dialogue. It reconciles per-turn costs against each dialogue's ledger scope. Fault fixtures covered a missing turn, a modified question, session reuse, unreconciled costs, cap refusal, and an unsettled request.

A dialogue has a maximum cap of **$0.19** across its three arms. Its assigned cap is reduced to the remaining campaign budget when necessary. Historical reservations stay in the project ledger and count against its available headroom. Resolving an old reservation does not increase the new campaign cap. A new unresolved charge stops the run and preserves the captured attempts.

The reviewer verifies sealed snapshots before reading the blinded packets. Direct SEC links are checked against the recorded filing and disclosure cutoff alongside inline evidence IDs. The promotion calculation pools both independent splits only after all scheduled attempts and manual reviews are present in the same sealed campaign. Simulations are excluded. The criteria remain a majority of improved route-balanced dimensions against both controls, all dimensions above 80, no material errors, and total tokens, median latency and p95 latency at most 1.20 times the single Agent's.


#### Frozen replay after the Data contract revision

Replayed the historical 63-turn schedule in order with local PostgreSQL and exact archived provider receipts. The dataset, rubric, release profile, filing publication and 528 financial facts were held fixed. A separate receipt archive supplied the exact query vectors for one turn. Its Writer still needed a response to a different request payload. The final replay had **27 scoreable turns**. The first incomplete turn in each affected dialogue lacked a Writer response in ten cases or a query-vector receipt in one case. This also left 25 later turns without a complete prefix. The 36 unverified turns have no new grade.

| Paired subset only | Frozen single Agent | Released Supervisor | Contract candidate |
| --- | ---: | ---: | ---: |
| Strict delivery | 26/27 | 26/27 | 27/27 |
| Required numbers correct | 17/17 | 17/17 | 17/17 |
| Completeness | 100 | 99 | 100 |
| Truthfulness | 100 | 100 | 100 |
| Evidence faithfulness | 100 | 100 | 100 |
| Relevance | 84 | 95 | 93 |
| Clarity | 88 | 95 | 93 |

The five rubric dimensions use the same 20 answerable turns. Two changed responses were reviewed against the original criteria and admitted sources. The other 25 transferred prior grades only when answer text, outcome, disclosed cutoff, reported sources, clarification state and cited evidence matched. The subset is selected by receipt availability. Promotion still requires live independent scores, verified token and latency budgets, and a completed historical compatibility check for the same revision.

The independent preflight now pins this candidate and the original two comparators. Its 15-turn schedule, route mix, publication and scoring contract are unchanged. The 45-attempt simulation passed again with no external requests. Historical cold-run charges still estimate **$0.27–$0.66**, with a sum of medians of **$0.46**. Live acceptance and new billing remain pending.


#### Resource attribution with a shared warm-cache replay

Replayed all three arms sequentially with the same ordered receipt pool, application cache and PostgreSQL publication. Only **22 turns** had an intact replay history in all arms. This subset has 13 Research, seven Data and two mixed turns. Archived model tokens count the original usage of the exact requests executed by each arm. Local latency includes SQL and orchestration. Live provider latency, new charges and embedding usage are outside this comparison.

| Expected route | Turns | Single Agent model tokens | Released Supervisor model tokens | Contract candidate model tokens |
| --- | ---: | ---: | ---: | ---: |
| Research | 13 | 35,849 | 33,370 | 28,153 |
| Data | 7 | 81,865 | 256 | 0 |
| Mixed | 2 | 32,832 | 36,469 | 35,919 |
| Total | 22 | 150,546 | 70,095 | 64,072 |
| Model requests | 22 | 13 | 8 | 6 |
| Local p50 / p95 | 22 | 90 / 170 ms | 47 / 149 ms | 51 / 151 ms |

Planning and reranking required no archived model requests on these shared warm-cache turns. The Single Agent invoked the Writer six times on the seven expected Data turns. The current Supervisor completed that stratum without model requests. The two mixed turns still used about 9% more model tokens than the Single Agent. The subset supports a local resource diagnosis. The cold-cache token, latency and cost gates still require the independent live matrix.

All 11 initial candidate replay gaps were on expected Research turns. Ten had exactly the same Writer request parameters, user payload and attached evidence as the earlier completed replay and differed in the Writer system text. The last lacked four exact query vectors. These misses leave another 25 later turns without a valid prefix. They give no new evidence of changes in answer quality or retrieval quality.


#### Promotion readiness and remaining evaluation cost

The promotion check binds both evaluation tracks to the same candidate revision. Historical preservation requires review of all 63 planned turns and at least the released Supervisor's strict-delivery and numeric counts. Independent acceptance requires both held-out splits from a completed live campaign. The combined report also enforces all five score floors, improved route-balanced scores on a majority of dimensions against both comparators, no material errors and the predeclared resource margins. An older completed candidate and a simulated campaign both fail the identity or execution checks for promotion.

Selective completion starts at 11 known missing requests and checks another 25 turns that depend on those prefixes. Repricing the corresponding historical receipts at their recorded list rates gives scenarios of **$0.065–$0.119**. The higher scenario includes the archived downstream calls. Fresh responses can change those calls, and the largest currently known Writer reservation is **$0.027**. A **$0.19** historical batch cap was verified in offline preflight using an isolated ledger. The production ledger preflight rejected the same cap with the current headroom. Historical completion and independent live acceptance are both pending, with no new provider calls.

#### Independent three-arm evaluation, December 12, 2026

**The candidate failed independent acceptance.** The two held-out splits covered 10 dialogues and 15 turns per arm. All 45 attempts completed, including two invalid answers across the three arms. Each arm started with a cold application cache per dialogue and kept its own history. All arms used the same filings, 528 facts, cutoff and rubric. The frozen control source was `b4a4bc190e56`, the candidate was `f424f556804b`. The controls used the single-agent tools workflow and the released Supervisor respectively.

Scores weight Data, mixed and Research equally. These groups contained 4, 5 and 4 answerable turns. Technical failures scored zero. Two additional evidence-boundary turns counted toward strict delivery only. The assistant reviewed anonymized answers against references, retrieved evidence and Data receipts before combining the scores. Answer format could reveal the workflow. There was no second reviewer or paid judge.

| Workflow | Completeness | Truthfulness | Faithfulness | Relevance | Clarity | Strict | Numbers | Material errors |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Single Agent | 91.7 | 85.3 | 85.3 | 62.7 | 70.0 | 9/15 | 14/14 | 0 |
| Released Supervisor | 91.7 | 87.7 | 92.7 | 69.3 | 69.3 | 7/15 | 13/14 | 2 |
| Candidate Supervisor | 85.0 | 80.3 | 85.3 | 62.0 | 68.3 | 9/15 | 10/14 | 1 |

| Workflow | Provider calls | Tokens | p50 | p95 | Peak list estimate |
| --- | ---: | ---: | ---: | ---: | ---: |
| Single Agent | 67 | 535,102 | 10.11 s | 14.04 s | $0.1872 |
| Released Supervisor | 62 | 509,975 | 8.86 s | 20.22 s | $0.1775 |
| Candidate Supervisor | 56 | 443,561 | 8.44 s | 14.39 s | $0.1555 |

Tokens include model input, output and query embeddings. Provider cache hits varied across arms. The candidate used 17.1% fewer tokens than the single Agent. Most savings came from reranking and writing. Planning still took 16 calls and 111,288 tokens, compared with 18 calls and 105,916 tokens for the single Agent. The resource gate passed. With 15 observations, nearest-rank p95 is the maximum.

| Expected route | Single strict | Released strict | Candidate strict | Candidate execution |
| --- | ---: | ---: | ---: | --- |
| Data | 3/4 | 1/4 | 2/4 | Three Data calls and one rejected plan |
| Mixed | 4/5 | 3/5 | 5/5 | Two parallel worker pairs and three Research-only answers |
| Research | 2/6 | 3/6 | 2/6 | Six Research-only answers |

- **Cross-company arithmetic.** Both plans for D33.T01 attached retrieval tasks to the two issuers but omitted the derived spread. Validation stopped execution before retrieval. Three required numbers went missing. The current percentage-point tool supports one issuer across periods only.
- **Follow-up units.** On D37.T02 the Supervisor requested a dollar difference. The Data selector saw the earlier percentage question and chose year-over-year growth. Join accepted the substituted operation. Both Supervisor versions returned 128.16% instead of the required USD 35.999 billion increase.
- **Research scope.** Several replies added unrelated obligations, treated related deferred revenue as all deferred revenue, or brought an export restriction into a demand scenario. Relevance and clarity fell below the threshold.
- **Sensitivity.** Leaving out one entire dialogue at a time reversed the majority comparison against both controls in only one of ten checks, when D33 was omitted. All ten dialogues remain in the official scores. This small test cannot establish an architecture-wide advantage.

The same revision has 27 verified historical turns out of 63. Historical completion remains pending. The independent result blocks promotion regardless of historical scores. Future tuning should treat these cases as known regressions and reserve fresh dialogues for confirmation.

#### Delivery contract regression after independent evaluation

The 15 previously held-out turns are now regression cases. The revised Supervisor (`e81227339fd7`) ran with the original history before each turn. The replay required matching Planner messages and reused the recorded plan, Research responses and evidence. It ran the financial tools against the verified 528 published facts, then reran receipt validation and Join. No provider was contacted.

| Check | Original live candidate | Revised fixed-prefix replay |
| --- | ---: | ---: |
| Strict delivery | 9/15 | 11/15 |
| Required numbers | 10/14 | 14/14 |
| Material errors | 1 | 0 |
| Route-balanced completeness | 85.0 | 100.0 |
| Truthfulness | 80.3 | 93.7 |
| Evidence faithfulness | 85.3 | 93.7 |
| Relevance | 62.0 | 77.0 |
| Clarity | 68.3 | 78.3 |

Two answers changed and were reviewed against the original rubric and references. The peer calculation returned 49.35% and 74.99%, with a 25.64 percentage-point spread. The amount follow-up returned USD 35.999 billion from two columns of the requested filing. The other 13 retained their answer text, status, source documents, financial rows and Join outcomes. Follow-ups retained the original history, including the failed comparison in the prefix of the next turn.

On the separate 63-turn chronological replay, 27 turns remained verifiable. All 27 passed strict delivery and all 17 required numbers matched. Ten missing Writer receipts and one missing query embedding request blocked those 11 turns and 25 dependent turns. The independent gate remains failed for the measured version. Confirming the new version requires fresh independent cases, live resource measurements and completion of historical checks.

#### Research presentation and replay coverage

In the opt-in Supervisor, Research can display validated answers without repeating each internal retrieval task as a heading. An isolated replay checked identical Writer requests and structured outputs, every section body, citation, gap and limitation. On nine eligible replies from the 15-turn regression, rendered length fell from 12,973 to 10,911 characters. On seven from a separate 16-turn development set it fell from 6,542 to 5,516. These are display lengths. No new generation, token savings or semantic gains were measured.

The chronological replay below used the same **27 of 63** turns for each arm. Twenty were answerable. The seven boundary turns contribute to strict delivery only. Changed answers received a separate assistant review against their source packets before scoring. These figures exclude 36 unverified turns and cannot substitute for a full evaluation.

| Arm | Strict | Numbers | Complete | True | Faithful | Relevant | Clear |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Single | 26/27 | 17/17 | 100 | 100 | 100 | 84 | 88 |
| Released Supervisor | 26/27 | 17/17 | 99 | 100 | 100 | 95 | 95 |
| Candidate replay | 27/27 | 17/17 | 100 | 100 | 100 | 93 | 93 |

The [new confirmation protocol](../data/evaluation/supervisor_balance/confirmation/README.md) reserves 11 dialogues for a separate prospective comparison. The local dry run exercised 51 attempt slots, isolated sessions, ledger reconciliation, missing rows, altered user prefixes and budget exhaustion. Simulation results carry no quality or latency scores.

#### Mixed dispatch regression

In the retired 15-turn evaluation, four of five expected mixed requests contained a Data proposal. Only two reached both workers. The previous handoff rejected a proposed pair lookup because the user also requested a ranking. A second task used an unrecognized total-sales name and referred to the same annual report within one message. The revised candidate validates these two cases. A fifth request still uses the full Research fallback because the Planner did not propose a separate cash-purchase task.

The table shows the two changed requests. For each new search, the replay required the complete query, method, target group, filing IDs, task ID, variant count and k to match a saved search. It recomputed the existing dense fusion ranking, keeping the rerank limit at 80. Ranks refer to the first chunk containing the indicated reference block, before reranking.

| Request | Search calls | Candidates up to 80 | Explanation block rank |
| --- | ---: | ---: | ---: |
| Peer amounts followed by the higher issuer’s drivers | 16 → 4 | 80 → 55 | 12 → 4 |
| Consolidated sales plus revenue recognition policy | 4 → 2 | 42 → 26 | 2 → 1 |

The first comparison used both cash-flow facts. The lower issuer's table left Research after Data had verified it. The second amount and disclosure used the same annual filing. Both revised Research requests stop before the first unavailable model receipt. The previous answer, latency and token counts cannot be transferred. **Four of five** now dispatch to both workers in the fixed-plan replay. This is a routing measure, not an answer score.

The 13 other turns matched the prior delivery-contract replay for the checked outputs. All 16 additional development cases matched the publication-lookup replay, including assignment routes, schedules, amounts, outcomes, sources, Join and answer text with fixed Research replies. The historical replay still has 27/63 verifiable turns. The prospective confirmation set remains separate.

#### Mixed explanation request isolation

Candidate `64c8688d3e69` removes duplicate numeric instructions from the Research writer's copy of a mixed request. The previous version narrowed the question but still sent the full resolved intent. The Supervisor retains that intent for Join and future turns. Standalone Research uses its original input.

Two retired cases ran through the graph with saved plans, local facts and recorded query vectors. Each used dense ranking and a second diagnostic ordering that applied saved reranker scores where available. Each ordering used both a cited explanation fixture and a missing-explanation fixture. In all eight comparisons the evidence text stayed identical and the verified amounts survived a missing explanation. The writer input shrank by an estimated 182 tokens for the peer comparison and 326 for the same-filing explanation under either ordering. Across seven previously recorded mixed inputs, user payloads fell from 71,388 to 69,256 estimated tokens. These counts exclude other calls. Neither fixture establishes answer quality or live latency.

Only 25/63 historical turns have matching receipts, down from 27 because two writer inputs changed. Of the remaining 38, 12 need a new writer response, one needs an embedding batch and 25 depend on missing conversation prefixes. On the matched subset, the candidate and released Supervisor tied at 25/25 strict delivery, versus 24/25 for the single Agent. All passed 14/14 numeric checks. The subset favors reusable work. At this stage the 17-turn comparison had passed offline preflight. The following section records the live result.

#### Independent confirmation on 17 new turns

**The opt-in candidate did not pass.** All 51 attempts completed on December 12, 2026. The two controls used source snapshot `b4a4bc190e56`, the candidate used `64c8688d3e69`. The [confirmation set](../data/evaluation/supervisor_balance/confirmation/README.md) included 11 dialogues with six follow-ups, 20 numeric checks and two evidence boundaries. The five scores weight Data, mixed and Research equally, with five answerable turns each. Strict delivery and resource metrics cover all 17 turns. Different questions and versions prevent a direct before/after comparison with the previous 15-turn test.

| Workflow | Completeness | Truthfulness | Faithfulness | Relevance | Clarity | Strict | Numbers | Material errors |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Single Agent with tools | 100.0 | 96.0 | 97.3 | 61.3 | 66.7 | 15/17 | 20/20 | 0 |
| Released Supervisor | 93.3 | 94.7 | 96.0 | 73.3 | 74.7 | 11/17 | 19/20 | 0 |
| Candidate Supervisor | 98.7 | 94.7 | 94.7 | 62.7 | 69.3 | 11/17 | 20/20 | 0 |

| Workflow | Provider calls | Tokens | p50 | p95 | Estimated cost |
| --- | ---: | ---: | ---: | ---: | ---: |
| Single Agent with tools | 77 | 558,212 | 8.40 s | 12.71 s | $0.19625 |
| Released Supervisor | 71 | 533,312 | 8.07 s | 10.39 s | $0.18482 |
| Candidate Supervisor | 79 | 591,508 | 9.09 s | 13.94 s | $0.20705 |

The candidate beat the single Agent on two dimensions and the released Supervisor on one. All three resource increases against the single Agent stayed below 20%. Planning accounted for 27,092 of the 33,296 extra tokens, including two recovery calls. Each workflow started with a fresh application cache per dialogue. Provider cache hits varied, and p95 is the maximum of 17 observations. One assistant reviewed masked answers against filing excerpts, citations and tool receipts. Formatting could reveal a workflow. There was no second reviewer. The majority criterion against both controls held in only two of eleven leave-one-dialogue-out checks.

**Routing explains why numeric accuracy alone is inconclusive.** Among ten expected Data or mixed turns, only one reached Data in the candidate, versus three in the released Supervisor. The candidate routed all five expected Data turns to Research. The nine fallbacks comprised two malformed or incompatible proposals, four scope or metric binding mismatches, a negated rate interpreted as an active request, an unmatched comparison across needs and an unbound relative prior year. One numeric check came from Data. The other 19 were delivered on Research-only paths.

Four answerable turns returned a partial answer. Three added unrequested gaps or periods. The fourth lost the TAC denominator definition when the reranker returned a singleton line reference. In a separate offline replay, expanding the singleton to a closed one-line range and revalidating recovered the definition without dropping existing evidence. Evidence grew from 3,168 to 3,603 tokens. No answer was regenerated or rescored. Two more strict failures arose from incorrect extra commentary about fiscal dates and cost growth.

The historical replay remains at 25/63 verified turns. The failed independent gate stopped further spending. These 17 turns now serve as regression cases. Future independent claims need fresh questions.

#### Supervisor validation regression

After inspecting the 17 turns above, we replayed each dialogue in order with the original 528 financial facts. Matching provider responses were reused and missing calls were run live. One reviewer knew the workflow. The same rubric covers 15 answerable turns across three equally weighted groups. Two boundary turns count toward strict delivery. These development results cannot replace the independent comparison.

| Supervisor version | Completeness | Truthfulness | Faithfulness | Relevance | Clarity | Strict | Numbers |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Original candidate | 98.7 | 94.7 | 94.7 | 62.7 | 69.3 | 11/17 | 20/20 |
| Assignment and line validation | 96.0 | 98.7 | 98.7 | 76.0 | 76.0 | 13/17 | 20/20 |
| With source recovery at Join | 100.0 | 100.0 | 100.0 | 77.3 | 77.3 | 15/17 | 20/20 |

Data dispatch rose from 1/10 to 10/10 with no false dispatches on the other seven turns. Nine requests were fulfilled by Data. A missing property and equipment value required Research in the specified filing. Across all 20 numeric checks, Data supplied 15 and Research supplied five. The five answerable Research turns averaged 52 for relevance and 64 for clarity. Two responses expanded the period or listed unrequested gaps. A shorter writing instruction on eight generations left both issues unresolved and introduced a percent versus percentage-point risk. We discarded it.

Language-model usage fell from 590,738 to 431,472 tokens across 17 turns, counting reused responses and excluding embeddings. The resource table above includes embeddings. New estimated spend was $0.06403 for the retained changes and $0.03084 for the discarded trial. Replayed timings cannot establish a latency improvement. Only 25 of 63 historical turns had complete replayable dialogue prefixes. Those 25 passed strict delivery and all 14 applicable numeric checks. The remaining 38 are unverified. The candidate stays opt-in pending the quality gates, a fresh comparison and live resource measurements.

#### Shared Research answers

On the same retired 17 turns, we held planning, ranking, evidence and fiscal scope fixed. First we separated current requests from historical context while still requiring one paragraph per need. Then we allowed one cited passage to answer related needs. The latter change also revised the writer instructions, so the comparison measures their combined effect. The same reviewer knew the variants. Strict delivery requires the requested result and correct behavior. The five dimensions capture quality differences even when delivery passes.

| Development variant | Completeness | Truthfulness | Faithfulness | Relevance | Clarity | Strict | Required numbers | LLM tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Previous Join revision | 100.0 | 100.0 | 100.0 | 77.3 | 77.3 | 15/17 | 20/20 | 431,472 |
| Separate scope only | 100.0 | 98.7 | 98.7 | 77.3 | 76.0 | 15/17 | 20/20 | 428,438 |
| Shared sections after validation fixes | 100.0 | 98.7 | 97.3 | 84.0 | 82.7 | 17/17 | 20/20 | 427,421 |

The scope-only trial used eight new generations ($0.02987). It misstated a sensitivity assumption in percentage points. In the shared version, six new generations ($0.02168) replaced six original requests. The other 40 language-model calls replayed matching receipts. Two of the six responses initially failed validation. The test disallowed additional model repairs. Replaying those exact responses after handling omitted empty gap lists and partial requests with supporting history produced the last row. No partial result was upgraded. The two evidence-boundary requests stayed partial.

Across the six changed generations, output tokens fell from 3,814 to 2,023. Matching the original live call receipts gave a generation-only median of 3.11 seconds before and 2.38 seconds after. Calls took place at different times and provider cache hits varied. These figures cannot establish end-to-end latency. The five answerable Research turns alone averaged 72 for relevance and 80 for clarity. One answer still added an extra fiscal year. Two explanations went beyond the evidence about mobile search share and the accounting treatment of returns.

The revised answers scored higher in three of five dimensions against the historical single Agent and five against the released Supervisor. Removing one dialogue at a time and reweighting the three strata preserved a majority over both controls in 10 of 11 checks. Removing the inventory sensitivity dialogue left only two wins against the single Agent. These figures cover development replay.

#### Model time and coverage audit

The [development receipt](../reports/public/supervisor-development-17.json) groups all 17 turns by expected task, including two Research boundary cases. It links each replayed model call to an original request with the same turn, inputs, output, usage and settled cost. Times below sum the duration of those original language-model calls. Provider cache hits and call dates varied. Nine of 13 embedding requests matched exactly, while four were subsets of older batches. All figures exclude embeddings and local work. End-to-end latency still requires a live comparison.

| Expected task | Turns | LLM calls, single → revised | LLM tokens, single → revised | Model seconds, single → revised |
| --- | ---: | ---: | ---: | ---: |
| Data | 5 | 18 → 7 | 158,447 → 49,623 | 37.35 → 15.70 |
| Mixed | 5 | 20 → 16 | 188,694 → 151,647 | 44.80 → 32.18 |
| Research | 7 | 22 → 23 | 210,404 → 226,151 | 55.65 → 53.05 |
| Total | 17 | 60 → 46 | 557,545 → 427,421 | 137.80 → 100.94 |

Reranking saved 19.98 model seconds and writing saved 16.18. Research used seven planning calls in both versions. Its planning inputs grew from 36,052 to 45,039 tokens. The writer received 90 evidence entries across those calls, up from 73. On a follow-up about the previous fiscal year, the plan added another year and doubled the writer's evidence from 14 entries to 28.

Six revised replies mapped 12 requested items and two pieces of history to nine visible sections. All 42 malformed variants failed validation. Six additional controls kept valid IDs and citations but substituted unrelated text. All six passed structural checks. Semantic review found two actual answers with under-supported secondary claims. Requiring full citation support in addition to strict delivery gives 13/17 for the single Agent, 15/17 for the prior Join and 15/17 for the revised candidate. The original rubric stays unchanged.

Run `python scripts/verify_public_evidence.py` to check dataset fingerprints, denominators, arithmetic and recorded control outcomes. Raw provider payloads stay private. The script cannot independently reproduce the reviewer’s judgments or measure live latency.

### Independent cross-check on 17 turns

On December 12, 2026, three versions ran the same [11 new dialogues](../data/evaluation/supervisor_balance/crosscheck/README.md) against familiar filings. The 17 turns include six follow-ups. Each version had its own session and a fresh application cache per dialogue. Execution order rotated across dialogues. The set is now reserved for regression.

| Version | Completeness | Truthfulness | Faithfulness | Relevance | Clarity | Strict delivery | Numeric checks | Material errors |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Single Agent with tools | 96.0 | 89.3 | 89.3 | 61.3 | 65.3 | 11/17 | 17/18 | 2 |
| Released Supervisor | 92.0 | 96.0 | 96.0 | 74.7 | 76.0 | 14/17 | 17/18 | 0 |
| Candidate Supervisor | 85.3 | 93.3 | 93.3 | 78.7 | 77.3 | 14/17 | 15/18 | 0 |

One assistant reviewed masked answers, conversation history and supporting evidence. Output style could reveal the version. Each quality score gives equal weight to five Data, five mixed and five Research turns. Scores use the existing 1–5 rubric scaled to 100, with technical failures counted as zero. The two evidence-boundary controls count toward strict delivery and usage.

| Version | Provider calls | Total tokens | Server p50 | Server p95 | Estimated cost |
| --- | ---: | ---: | ---: | ---: | ---: |
| Single Agent with tools | 78 | 545,961 | 9.65 s | 14.46 s | $0.19052 |
| Released Supervisor | 71 | 522,168 | 9.00 s | 17.18 s | $0.18149 |
| Candidate Supervisor | 66 | 487,868 | 8.73 s | 13.31 s | $0.16826 |

Usage includes generation and embedding tokens. Costs use returned usage at configured rates before discounts. Provider cache hits varied across versions. Timing ends just before the final database commit. The nearest-rank p95 is the maximum of 17 measurements. Removing the same early failure from all versions for a sensitivity check leaves a 7.5% token reduction against the single Agent.

**The candidate missed the quality gate.** It led on four dimensions against the single Agent and two against the released Supervisor. Promotion requires at least three against each, all five above 80, zero material errors and token and latency ratios at most 1.20 relative to the single Agent. The resource and material-error checks passed. Historical coverage stays at 25/63.

The candidate delivered all five mixed turns. Two used both workers. Three failures explain the strict delivery gap. The planner rejected a valid issuer selection after inheriting an exclusion. The financial join accepted one growth rate for two requests and omitted the underlying amounts. A comparison dropped the previous issuer. All three missed numeric checks were omissions.

### Supervisor regression and transfer

The December 12 development reruns use the retired cross-check questions above. Each dialogue starts in a separate session and continues from that version's own prior results. The two controls are their original runs. They share the same retrieval profile, filings, facts and rubric. They ran at different times, so latency and cache differences are descriptive.

| Run | Complete | True | Faithful | Relevant | Clear | Strict | Numeric | Material errors |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Single Agent | 96.0 | 89.3 | 89.3 | 61.3 | 65.3 | 11/17 | 17/18 | 2 |
| Released Supervisor | 92.0 | 96.0 | 96.0 | 74.7 | 76.0 | 14/17 | 17/18 | 0 |
| Ownership revision | 94.7 | 98.7 | 98.7 | 76.0 | 77.3 | 15/17 | 18/18 | 0 |
| Narrowed delivery | 97.3 | 100 | 100 | 90.7 | 89.3 | 16/17 | 18/18 | 0 |
| Full development rerun | 96.0 | 100 | 100 | 89.3 | 89.3 | 16/17 | 18/18 | 0 |
| [Transfer](../data/evaluation/supervisor_balance/transfer/inputs.jsonl) | 98.7 | 92.0 | 97.3 | 86.7 | 86.7 | 15/17 | 19/19 | 2 |
| [Replication](../data/evaluation/supervisor_balance/replication/inputs.jsonl) | 72.0 | 68.0 | 66.7 | 61.3 | 54.7 | 9/17 | 9/19 | 1 |

| Run | Code snapshot prefix | Calls | Total tokens | p50 | p95 | Estimated USD |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Narrowed delivery | 3fa8006144 | 54 | 370,357 | 6.15 s | 8.48 s | 0.12837 |
| Full development rerun | 0d5329002a | 58 | 386,463 | 6.15 s | 7.68 s | 0.13330 |
| Transfer | 619d5510ea | 63 | 457,728 | 6.76 s | 12.74 s | 0.15760 |
| Replication | 48a503de6b | 61 | 448,066 | 6.28 s | 13.25 s | 0.15380 |

The full development run passed 5/5 Data, 5/5 mixed and 6/7 Research turns, grouped by expected task. The remaining follow-up omitted the prior company. A separate two-turn check recovered both reports after a change to comparison binding (2/2, 50,610 tokens, $0.01725). The full result stays at 16/17.

Each independent panel has 15 scored answers and two boundary checks. Scoring follows the same [rubric](../specs/009-answer-evaluation/contracts/whole_answer_rubric.json). One assistant reviewed the outputs with knowledge of the version. Both panels use familiar filings. They test new questions and dialogues, with no simultaneous control arms. They cannot establish a comparative production win.

- **Transfer failed the material-error gate.** A prior issuer inherited the new issuer's year. An extra note converted $3.2 billion to 3.2 亿美元 instead of 32 亿美元. Every required numeric check passed, illustrating why all extra claims need review.
- **Replication missed all five thresholds.** The cross-year comparison used the correct reports but included unwanted detail. A follow-up lost its temporal provenance. A split ratio conflicted with the cited share count. Growth rounded to 34.33% instead of 34.34%. One boundary answer broadened the scope. Three final Data turns had no provider submission because remaining batch funds were below the answer reserve. They score zero. The other 14 turns had a 6.76 s median. Four mixed requests ran in parallel, nine turns used Research alone, and four stopped before routing completed.

Offline checks subsequently recovered a literal prior FY and corrected the cited split and rounding examples. No live score was replaced. The next acceptance run needs new questions, enough room for the final reservation, and a frozen version. The candidate remains opt-in.

### Offline readiness after replication

We replayed 48 available planner receipts across the full development rerun and two transfer panels. Three budget stops had no response to replay. Four plans need new downstream responses. In the conditional comparison, two per-company needs shared a literal ranking request. Data verified both amounts and passed just the selected company to Research. A separate request that could refer to an annual filing or an amendment stayed in Research. The join now shares an adjacent heading only for identical issuer and document sets. This changed two renderings and preserved their partial or answered status.

The scoped Supervisor now tests the existing compact answer reserve against both project and batch room under the same lock. Full call ceilings and the independent request cap still apply. With $0.15380 already used and the actual three remaining planning prompts, a temporary ledger admitted two of the last three plans under a $0.19 batch cap. It admitted three at $0.20 when using the same starting project room. These simulations use minimum, median and maximum planning costs from eight historical one-call deliveries. They assume no downstream calls and cannot establish answer quality or guarantee completion.

The [generalization panel](../data/evaluation/supervisor_balance/generalization/inputs.jsonl) uses 17 slots, 15 answerable turns weighted equally by expected route, two boundary checks, every dimension strictly above 80 and no material errors. All technical failures remain in the denominator. A candidate-only run cannot establish comparative production promotion.

### Generalization results

On December 12, 2026 the frozen Supervisor (`dbd4961664c6`, dataset `1f9ab8e80347`) ran all 17 turns in 11 isolated sessions. Each dialogue started with an empty application cache and used its own preceding answers. The new questions covered the same filing corpus. The reviewing assistant knew the version and checked the answers against source material using the [whole-answer rubric](../specs/009-answer-evaluation/contracts/whole_answer_rubric.json). No paid judge was used.

| Intended task | Strict | Completeness | Truthfulness | Faithfulness | Relevance | Clarity |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Data | 4/5 | 92.0 | 88.0 | 88.0 | 100.0 | 84.0 |
| Mixed | 5/5 | 100.0 | 96.0 | 100.0 | 92.0 | 80.0 |
| Research | 6/7 | 100.0 | 96.0 | 96.0 | 72.0 | 76.0 |
| Overall | 15/17 | 97.3 | 93.3 | 94.7 | 88.0 | 80.0 |

**Acceptance failed.** Clarity was exactly 80 and one answer contained a material error. All 19 numeric checks passed. Nine of 11 dialogues passed every turn. Both boundary cases passed. No attempt stopped early.

- D113.T01 gave the correct annual cash flow proxies and signed difference, but the lead sentence reversed the direction. The planner selected the right formula. The delivery validator rejected a request for the change between two computed values, so Research wrote the answer.
- D109.T02 answered the goodwill question for the right issuer, but repeated the prior comparison, added unrequested amounts and claimed it had only searched that issuer. The actual goodwill query included both issuers.

Execution used Research alone 12 times, Data alone twice and both workers in parallel three times. The 71 provider requests used 496,897 DeepSeek input tokens, 26,342 output tokens and 611 Voyage tokens. Median server time was 6.64 s and nearest-rank p95 was 13.37 s. Estimated spend was $0.18069 of $0.24 at configured rates. Reranking accounted for 238,636 tokens and $0.08113.

After sealing the scores we replayed all 17 frozen proposals offline. The revised delivery check routed D113.T01 to the existing cash flow bridge. Verified operands gave 73,266 minus 72,764, an increase of 502 million USD. The other 16 answers were unchanged. The live result stands. This panel is now reserved for regression.

### Worker ownership replay

On December 13, 2026 we replayed the eight saved **model** proposals from the annual calculation pilot against the same 528 filing facts. This checks dispatch and computation after planning. It does not measure the revised prompt, fresh retrieval, latency, cost savings or an independent acceptance score.

| Check | Recorded run | Offline replay |
| --- | ---: | ---: |
| Model proposals with a usable Data assignment | 3/8 | Same replies |
| Turns executed by Data | 3/8 | 8/8 |
| Research executions on these numeric-only requests | 6/8 | 0/8 |
| Data results matching the separate arithmetic references | 3/3 | 8/8 |

Four replies omitted the assignment. One repeated the metric in the operation field. The runtime recovered those five from the quoted objectives, issuer and year scope, then validated them. In one already delegated turn a source restriction had caused an extra Research task. The revised workflow binds the filing directly. The three-year mean net margin now has one verified result of 7.55%. The recorded answer had also claimed 10.0%.

For a separate regression check, the same 65 usable historical turns retained their previous routing decisions, receipts, Join results and outcome classes. All 59 comparable answers matched the prior offline version. Six turns still require new generation. Three earlier budget stops had no usable execution to replay. [Contract and examples](architecture.md#supervisor-and-worker-ownership) · [Tests](../tests/test_supervisor_delivery.py).

### Annual calculation composition

On December 13, 2026 we replayed four historical cohorts with provider access disabled. The comparison baseline already included the cash flow change fix. We preserved conversation prefixes and supplied the saved planning replies to both versions. A changed Research plan could not reuse a previous generated answer.

| Check | Result |
| --- | --- |
| Historical snapshots | 68 across four cohorts. Three previously exhausted their budgets and had no usable run. |
| Decisions and delivery | 65/65 unchanged routing, per-need statuses and outcome classes. Data executed in 30. |
| Comparable answer text | 58/59 identical. One cash flow answer retained the correct signed difference and now cites its four inputs. Six other turns lacked compatible generation receipts. |
| New combinations | 8/8 matched independent arithmetic and the expected units, citations and filing versions. |

The eight [integration cases](../tests/test_financial_workers.py) use fixed proposals, the real Supervisor graph and facts extracted from local SEC filings. Each reads facts once. Amounts below are USD millions. All use FY2025 10-K originals and their annual comparison columns.

| Requested calculation | Result |
| --- | ---: |
| AMD cash flow proxy, FY2025 vs FY2024 growth | 180.04% |
| Micron cash flow proxy, FY2023–25 mean | −1,442.67 |
| AMD net margin, FY2025 minus FY2024 | +6.15 pp |
| AMD minus Micron net margin, FY2025 | −10.33 pp |
| Micron gross margin, FY2023–25 arithmetic mean | 17.68% |
| AMD net margin, FY2023–25 arithmetic mean | 7.55% |
| Micron operating cash flow, FY2024–25 mean | 13,016 |
| AMD minus Micron cash flow proxy, FY2025 | +5,067 |

The cash flow proxy subtracts gross cash purchases of PP&E from operating cash flow. [Negative controls](../tests/test_supervisor_delivery.py) cover incomplete years, inconsistent filings, conflicting values, unsupported operations, invalid currency or periods and changed receipts. An explicit report restriction remains separate from fact years in the same clause. Run the local checks with `python -m pytest -q tests/test_financial_workers.py tests/test_supervisor_delivery.py tests/test_planning.py` after preparing the source corpus.

These tests validate execution given a proposal. Live proposal selection, end-to-end rubric scores, token use and latency remain unmeasured for this revision. The historical acceptance decision stands.

### Supervisor contract checks · December 2026

These offline checks cover the optional financial workflow. They do not change published answer scores. The replay used frozen plans and responses. Manually annotated trials supply the new execution fields without asking a model to predict them.

| Check | Before | Revised, archived fields | Revised, annotated fields |
| --- | ---: | ---: | ---: |
| Exact Research document set | 120/288 | 204/288 | 288/288 |
| Data pinned to the requested edition | 72/228 | 156/228 | 228/228 |
| Incorrect metric, scope or calculation proposals blocked | 3/6 | 6/6 | 6/6 |
| Equivalent requests accepted | 0/4 | 0/4 | 4/4 |

The source test rotates 24 templates over four synthetic issuers and three fiscal years. Each filing has an amendment. Only 19 templates require a unique Data edition. In a separate test, reversing a proposed version while preserving the question blocked 180 of 228 requests. All 48 remaining requests relied on verbal descriptions of the edition. Trace flags those choices for review. This is a deliberate failure injection, not a natural error rate.

The archived replay preserved all 65 comparable fingerprints and 54 search scopes. Six unresolved cases stayed unresolved. Three budget stops had no comparable planning result. In ten annotated numeric and mixed pilot turns, the same financial receipts reached Join. Nine final texts matched the prior offline replay. One omitted individual rates when the request asked only for the gap. [Source tests](../tests/test_planning.py) · [Delivery tests](../tests/test_supervisor_delivery.py) · [Explanation tests](../tests/test_supervisor_ownership.py)

Before promotion, measure native planning, fallback, answer quality, cost and latency on chronological dialogues and a fresh holdout. Test verbal edition choices separately, including exclusions, corrections and changed instructions. Keep failures in the denominator.

### Supervisor history and mixed answers

Eight first turns exposed a routing issue. Two filing-edition questions entered the history router before planning. One stopped for clarification and the other cited an amendment outside the requested scope. The live run scored 70 for relevance and 72.5 for clarity.

With providers disabled, all eight now reach Supervisor planning first. Six recorded proposals preserve their outputs with the Writer fixed. The two earlier bypasses have no Supervisor receipt. Simulated proposals exercise their downstream filing filters only. These checks establish routing and contract behavior. Native edition selection, answer quality, latency and cost still need a live retest.

[Regression cases](../tests/test_supervisor_memory.py) · [Workflow](architecture.md)
