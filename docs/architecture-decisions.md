# Architecture decisions from filing retrieval to Supervisor D

[简体中文](architecture-decisions.zh-CN.md) · [Project overview](../README.md) · [Architecture and code](architecture.md) · [Retrieval experiments (Chinese)](experiments.md) · [End-to-end evaluation](evaluation.md)

**“Compare free cash flow at two companies. Which grew faster? Explain the change only for the faster-growing company.”** This example illustrates the workflow. Each experiment below identifies the questions it actually tested.

The first implementation gave the model both the financial statements and management’s discussion. Even with the right passages, it could read the wrong year, reverse a subtraction or explain both companies.

The current workflow first resolves the free cash flow formula, the periods and whether growth means a percentage or an absolute change. When the inputs are available and the tools support the calculation, Data returns both results with sources. The Supervisor checks the comparison before asking Research for disclosures from the selected company. It then writes the explanation from those passages. A request for the two figures alone skips that writing step.

Three traces shaped the design. Retrieval traces showed that most missing evidence had already reached the candidate pool. A dispatch trace showed how a valid formula could fail at the handoff to Data. Model usage records showed the cost of drafting a mixed answer twice, with no gain in strict passes on the mixed questions tested.

## Decisions at a glance

| Problem | Decision | Evidence |
| --- | --- | --- |
| [Table values lost their context](#tables) | Preserve headers, units, periods and sources. Expand parent sections selectively. | Hybrid Recall@10 rose from 74.67% to 94.67% with the same retrieval settings. |
| [Retrieved evidence never reached the writer](#retrieval) | Test reranking and context selection under fixed input budgets. | Mean evidence coverage rose from 47.34% to 67.66% across 20 questions. |
| [A follow-up returned to an earlier topic](#memory) | Store confirmed comparisons separately from the current topic. Keep a two-turn window. | Supplied summaries recovered 2/2 older references. The live model recovered 1/2. |
| [The numbers were right but the direction was wrong](#workers) | Let the model specify the calculation. Have tools execute it and return the operands. | Data executed 3/8 requests initially and 8/8 after replaying the same plans with revised validation. |
| [Development gains failed to transfer](#evaluation) | Balance task types and report delivery separately from answer quality. | Only 2 of the 63 historical turns were answerable mixed requests. |
| [Drafting and reviewing added cost](#writer) | Let the Supervisor write from evidence and perform the final checks internally. Remove the separate Join node. | Across 57 turns per version, D used 24.7% fewer tokens than B. |

Retrieval coverage, successful tool execution in a replay and end-to-end pass rates have different denominators. Each comparison below stands on its own.

<a id="tables"></a>

## 1. How much of a financial table should a chunk preserve?

A 10-K often shows three years side by side. The filing year helps locate the report, but each column has its own fiscal period. A row of values can also lose the heading that says “in millions.”

On the early development set, the experiment held queries, grouping and retrieval settings fixed and changed how the index represented structured chunks. Adding table context raised dense Recall@10 from **83.11% to 87.11%** and hybrid Recall@10 from **74.67% to 94.67%**. Expanding the parent section as well brought the hybrid result down to **92.00%**.

Ingestion now preserves nearby table context and source locations. Financial lookups check the period of each fact. The hybrid result applies to that early configuration. The current service uses dense retrieval followed by LLM reranking.

[Chunking code](../src/finrag/ingestion/chunk.py) · [28 early configurations](../reports/public/experiments/v1_dev.json)

<a id="retrieval"></a>

## 2. Why did answers lack evidence when retrieval coverage was high?

The 20 complex questions required 225 evidence groups. Coverage is the fraction of required groups found for each question, averaged across questions. The last column counts individual groups lost at each stage, so questions with more required evidence contribute more to those counts.

| Stage | Mean coverage | Evidence lost at this stage |
| --- | ---: | --- |
| All candidates | 94.47% | 16 groups never surfaced |
| Top 80 candidates | 80.95% | 33 groups fell outside the cutoff or had incomplete passages |
| Final context, up to 30 items and 8K evidence tokens | 47.34% | 74 groups reached the top 80 but were left out of the context |

**About six in ten of the 123 missing groups had already reached the top 80.** With the candidate pool and per-question input budgets fixed, changes to LLM reranking and context selection raised the number of groups included from 102 to 146. Mean coverage grew by **20.32 percentage points**. This experiment stopped before answer generation, so it measured no change in answer accuracy.

| Follow-up experiment | Observation | Decision |
| --- | --- | --- |
| Rerank every candidate | Keeping tables intact, coverage rose from 67.66% to 71.45%. Both versions found all required evidence for 4/20 questions. Pool sizes ranged from 29 to 573. | Cap reranking at 80 candidates to limit cost per question. The optimal cutoff is still unknown. |
| Focus the subqueries | Coverage rose from 67.66% to 69.81%. Only 2 questions improved. | Inspect which parts of a request still lack evidence alongside the average. |
| Replace the second vector query with BM25 | With 342 SQL calls in each run, coverage rose from 67.66% to 71.53%. Questions with complete evidence rose from 4 to 5. | Keep BM25 as an option pending end-to-end tests on new questions. |
| Use a dedicated cross-encoder | On the same dense candidates, coverage was 59.20% for the cross-encoder and 67.66% for the LLM. The LLM also saw individual tasks and company scope. | Retain the LLM reranker. A comparison of the models alone would require equivalent inputs. |

Index choice also depended on how many rows survived filtering. On **100,000 synthetic vectors** without filters, SQL p95 was 5.52 ms for HNSW and 450.06 ms for exact search. When filters retained only 1% of rows, exact search was faster at 6.39 ms versus 10.94 ms for HNSW. Company and fiscal-year filters can change which strategy is faster.

[Evidence losses](../reports/public/experiments/funnel.json) · [Reranking](../reports/public/experiments/rerank.json) · [Query and reranker combinations](../reports/public/experiments/serving.json) · [ANN settings and limitations (Chinese)](experiments.md#ann与规模条件)

<a id="memory"></a>

## 3. What should survive a change of topic?

A user selects restated figures for a segment comparison, asks about consolidated profit, then says “go back to those two segments.” If the latest topic overwrites the comparison baseline, the next answer can use the right company and the wrong accounting basis.

PostgreSQL stores the conversation. The planner reads the last two turns and confirmed state, including which turn established each choice and whether the user requested a temporary switch or a lasting replacement. It resolves references and omitted details while creating retrieval tasks. This avoids a separate rewrite call on every turn. When multiple baselines fit, the system asks the user to choose.

**Would an on-demand summary help?** In a 32-turn replay, both versions passed 5/5 checks for confirmed baselines outside the window. Supplied summaries recovered two earlier discussions that had never become confirmed baselines. Strict passes rose from 30/32 to 32/32.

In a four-turn live pilot, the model looked up history on both occasions but recovered the right information only once. The other summary lost the link between an original instruction and a later correction. Validation rejected it and the system asked for clarification.

The replay tested whether the system could use an accurate summary. Live calls also tested whether the model could produce one. The default remains structured state with a short window.

[Memory experiments and failures (Chinese)](conversation-memory-evaluation.zh-CN.md) · [Session implementation](../src/finrag/serving/conversation_api.py) · [Memory and planning contracts](architecture.md#memory-supervisor-and-answer-contracts)

<a id="workers"></a>

## 4. Which responsibilities should move out of a single RAG workflow?

In one annual comparison, a cash flow proxy rose to $73,266 million from $72,764 million. The answer showed the correct figures but described the change in the wrong direction. The trace showed that the planner had chosen the right formula. The old delivery contract could not express subtraction between two calculated results, so the request went to Research. After the contract change, offline replay returned **an increase of $502 million**. The original live result still counts as a failure.

| Owner | Responsibility and output |
| --- | --- |
| Supervisor · planning | Use the request and confirmed history to identify companies, filings, periods, operations and dependencies for each task. Application code checks sources, units and operand order. |
| Data | Read source-linked financial facts and compose supported calculations. Return results, operands and units or identify missing inputs. |
| Research | Retrieve passages and citations within the authorized scope. Leave figures already calculated by Data intact. |
| Supervisor · delivery | Check that the visible answer covers the requested figures and explanations. Citation checks establish provenance. Whether the evidence supports a causal explanation still requires review. |

**Where did delegation fail?** An offline comparison held the accepted plan, evidence, generation messages and model reply fixed while switching between the original RAG and Supervisor entry points. All five pairs matched on answer text, outcome and citations. Without the fixed inputs, the two paths would have sent different generation messages in all five cases. That finding motivated separate tests for task splitting, prompt inputs and delivery checks.

On another eight calculation requests, the model produced valid Data assignments for only **3/8**. Replaying those proposals with recovery logic that used the stated objectives and scope brought actual Data execution to **8/8**. Unnecessary Research executions fell from six to zero. The gain measures what application code could recover from the same model outputs. A later replay of 126 traces from two models increased authorized Data assignments from 9 to 13 on 16 comparable inputs, leaving three unresolved.

**When can the workers run in parallel?** “Look up revenue and list supply risks” allows concurrent work. In the opening example, Research must wait for Data to identify the faster-growing company. In an offline test with a fixed Research delay, parallel execution saved just 1.62 ms at the median for an ordinary lookup. Injecting a 60 ms delay into Data increased the median saving to 69.84 ms. All 16 pairs agreed under each workload. Live model latency requires a separate test.

[Entry-point comparison](evaluation.md#controlled-rag-entry-and-supervisor-ablation) · [Delegation replay](evaluation.md#worker-ownership-replay) · [Composed calculations](evaluation.md#annual-calculation-composition) · [126 traces](evaluation.md#paired-contract-replay) · [Scheduling experiment](evaluation.md#offline-supervisor-scheduling-comparison)

<a id="evaluation"></a>

## 5. Why did development gains fail to transfer?

On the early multi-turn development set, strict passes rose from 28/49 to 49/49. The scoring policy at the time assigned zero to missing answers. Of the 26.51 points gained in completeness, **16.28 came from restoring delivery on seven turns**. The other 10.23 came from the 36 turns both versions answered. A single average would have obscured how much of the gain came from getting an answer to the user.

In a later Supervisor comparison, strict passes rose from 55/63 to 60/63 on the historical development set. On independent questions, the candidate passed 14/17 and the released version passed 15/17. Two unanswered Data requests cost six numeric checks. The 63-turn historical set contained 49 original turns, two clarification controls and 12 routing probes. Only two turns were answerable mixed requests, giving little evidence for choosing between designs for mixed questions.

The **balanced 40-turn development set** gives Data, Research and mixed requests 12 answerable turns each, plus four boundary and clarification cases. Each version starts every dialogue with an empty session and uses its own preceding answers. Once reviewed, holdout questions become regression cases.

- **Delivery rate** measures how often answerable requests receive substantive content. Necessary clarifications and justified refusals to guess are assessed separately.
- **Answer quality** covers completeness, truthfulness, faithfulness to evidence, relevance and clarity on delivered answers. The comparison also examines the subset both versions answered.
- **Strict passes** require the expected behavior, task completion, correct numbers, supporting evidence, a score of at least 3/5 on each applicable dimension and no material errors. A dialogue passes only when every turn passes.

[Breakdown of the 49-turn gain (Chinese)](conversation-results.zh-CN.md) · [Historical qualification results](../reports/public/supervisor-qualification.csv) · [Dataset audit (Chinese)](evaluation-framework.zh-CN.md) · [Scoring rubric](../specs/009-answer-evaluation/contracts/whole_answer_rubric.json)

<a id="writer"></a>

## 6. Why D became the default, B stayed available and the Critic stayed off

The letters here identify **how the final answer is written**. Earlier experiments on tools, memory and routing used A, B and C for different comparisons.

| Design | How it works | Evidence behind the decision |
| --- | --- | --- |
| A · Rule-based assembly | Code combines the worker outputs using fixed rules. | Only 2/5 mixed questions passed in a historical 17-turn run. That prompted a check for explanations lost during assembly. |
| B · Research draft | Research drafts an answer. The Supervisor combines the worker results, writes the explanation and checks delivery. | Strict passes rose from 10 to 13 in the historical 17-turn comparison. Holding upstream inputs fixed traced only one of the three new passes directly to the writer. |
| C · Draft plus Critic | A separate reviewer advises the Supervisor before it writes. | B and C both passed 12/12 mixed turns with the same history, worker outputs and 119 passages. The Critic used 70,528 tokens and recommended keeping every draft. Some scores rose, but variation in the writer’s responses could explain the difference. |
| **D · Evidence only** | Research returns cited passages. The Supervisor writes from the evidence and checks each claim. | This removes the intermediate draft. Final checks remain, with one repair if the budget allows. If the explanation fails validation, the answer keeps verified figures and flags the missing explanation. |

The earlier A/B comparison also exposed a delivery problem. B computed 18 of 19 required figures internally but showed only 13. A correct average is still incomplete if the user also asked for the annual values. Numeric checks therefore inspect the final text the user sees.

### End-to-end comparison on the same code revision

B and D each ran 40 development turns and 17 previously examined regression turns with GPT-5.6 Terra and Voyage. Each used separate sessions and application caches. The totals below cover all 57 turns per version.

| Metric | B · Research draft | D · Evidence only |
| --- | ---: | ---: |
| Strict passes / complete dialogues | 51/57 · 17/23 | 52/57 · 18/23 |
| Answerable turns delivered / numeric checks passed | 49/51 · 43/49 | 48/51 · 42/49 |
| Mixed turns passed / tokens on mixed turns | 16/17 · 482,626 | 16/17 · 284,951 |
| Total calls / tokens | 179 · 820,351 | 159 · 617,834 |
| Per-turn p50 / p95 | 8.36 / 13.71 s | 7.86 / 10.50 s |
| Cost recorded in the usage ledger | $1.9052 | $1.4802 |

**Efficiency drove the switch to D.** It used fewer tokens on all 17 mixed turns and finished faster on 16. Overall, D used **24.7% fewer tokens**, cost **22.3% less** and reduced p95 latency by **23.4%**. The mixed writer currently supports one explanation objective in one verified filing. Requests for explanations across filings still need a separate check for omissions.

**The trade-off was coverage and relevance.** Both versions passed 13/17 regression turns, but D delivered one fewer answer. On the 12 turns both answered, completeness tied at 95 and relevance fell from 88.33 to 81.67. Each version ran each turn once, without independent blind review. A stronger test of generalization would use unseen questions involving multiple companies, different filing versions and multistep calculations. It should track missed answers, reversed comparisons and irrelevant explanations.

[Earlier writer and Critic comparisons](evaluation.md#earlier-supervisor-b-comparison) · [Paired B/D measurements](../reports/public/supervisor-bd-57.csv) · [Full evaluation](evaluation.md) · [Claim validation code](../src/finrag/financial/claim_validation.py)
