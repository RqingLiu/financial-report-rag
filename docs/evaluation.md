# Evaluation evidence and limits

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

U11 is the largest numeric regression: the answer had source values but omitted all requested absolute-growth calculations, reducing passes from 15 to zero. Other failures include a wrong trend summary, calculation after premature rounding, and calendar-year versus report-FY confusion. Better evidence coverage alone did not solve those generation errors. Provisional item and whole-answer judgments, exact excerpts and paired comparisons are saved locally under `reports/answer_eval/current_default_20/`; human calibration is still required.

## Six-case reliability and arithmetic follow-up

Only U01/U02/U04/U06/U11/U15 were rerun, twice, retaining both rounds. Both delivered 6/6 answers versus 3/6 in the default control; answer-structure repair was exercised on U15. The original SQL timeout was not reproduced in read-only hot-cache probes. A real PostgreSQL timeout injection verified rollback and one bounded recovery, not the original root cause.

The second arithmetic candidate used identical plans and evidence for U04/U06/U11. Numeric passes were U11 **0→17/20**, U04 **3→0/9**, U06 **1→3/16**. Across all six, including the three recovered deliveries, required numeric passes were **4→46/84**. That aggregate is strongly affected by delivery recovery and must not be described as uniform semantic improvement. U04 developed a new growth-rate summary error; U06 still confused cross-period accounting effects and an unsupported zero value. The first round also exposed a truncated worksheet and an inverted turnover-days derivation.

Default changes are limited to bounded SQL recovery/diagnostics and one answer-contract repair. The arithmetic tool and experimental generation prompt remain explicitly opt-in. Source-literal checks plus correct Decimal arithmetic do not prove financial operand/formula selection. No company or question-specific rules were introduced. Full local verdicts and paired controls are in `reports/answer_eval/targeted_fix_v2/`; frozen Golden values/tolerances and the original 20-question report were not changed.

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
