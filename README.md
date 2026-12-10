# Financial Report RAG

[English](README.md) · [简体中文](README.zh-CN.md)

## Overview

A SEC annual-report research application built with Python, LangGraph, PostgreSQL/pgvector, Voyage embeddings and DeepSeek. It answers company and financial-period questions with source citations and lets users inspect how each answer was produced. The current published corpus contains **5 companies, 16 filings and 4,961 chunks**; source manifests are versioned, while the database and original filings are prepared separately.

- Parse SEC HTML and tables into source-linked blocks and chunks; publish documents atomically.
- Turn a question into a validated company/period plan, retrieve and rerank evidence, then generate a cited answer. Missing periods are disclosed or clarified when material.
- Inspect node state changes, timings, nested calls, evidence and source-code locations in the local workflow explorer.
- Apply shared request/cumulative budgets, bounded attempts, a cooperative deadline and cancellation.

Answers use the published corpus; the agent does not browse the Web autonomously. Forecasting, valuation and autonomous evidence-retry loops are not implemented. Single-turn queries and the opt-in local conversation UI share the research graph. The conversation entry stores turns in PostgreSQL and exposes the history and source trace for each reply.

## Evaluation results

| Configuration or run | What it represents |
| --- | --- |
| [Default serving](configs/serving.json) | The regular local API and demo. Dense HNSW retrieval, Top 80 LLM reranking, cited generation, and request limits. The live conversation entry is opt-in. |
| [Frozen development candidate](configs/conversation-memory-evaluation.json) | Explicit evaluation profile with source-verified lookup, calculations, and reuse. It produced the 49-turn development results below. |
| [Independent memory acceptance](docs/conversation-memory-evaluation.zh-CN.md#独立验收与离线复核) | Two experiments on the same frozen downstream profile. A uses structured state and the last two user turns. B adds on-demand summaries. |
| [Financial tool and Supervisor candidates](docs/architecture.md#financial-tool-and-supervisor-candidates) | Separate opt-in comparison of the existing workflow, typed financial tools, and a Supervisor with Data and RAG tasks. |

### Model-backed Supervisor · 2026-12-09

The opt-in Supervisor interprets the request and conversation scope, assigns Data and Research tasks, and checks the receipts before sending one answer. Independent tasks can run concurrently. When an explanation needs a computed result, the Supervisor verifies the Data receipt first. Data reads verified annual facts and calculates with Decimal. It can ask a model to choose between two permitted operations. Research reuses the existing retrieval, reranking and cited generation workflow. [Graph, state and contracts](docs/architecture.md#financial-tool-and-supervisor-candidates).

Both arms used the same 16 filings, 528 source-linked facts, retrieval settings and rubric. The final paired run covered 49 development turns, two clarification controls and 12 independent probes. The five scores use all 50 answerable turns per arm.

| Result | B · single Agent with financial tools | C · model-backed Supervisor |
| --- | ---: | ---: |
| Completeness / truthfulness | 99.20 / 98.80 | 97.20 / 96.40 |
| Evidence faithfulness | 99.20 | 97.20 |
| Relevance / clarity | 86.40 / 89.60 | 89.20 / 91.20 |
| Strict passes / required numbers | 61/63 · 22/24 | 60/63 · 24/24 |
| Median / p95 latency | 0.63 s / 15.07 s | 1.95 s / 14.60 s |
| New API cost at list rates | $0.25392 | $0.29079 |

All five C scores exceeded 80 on the final paired run and the six-case holdout. On the holdout, C passed **5/6** cases and **5/5** required numeric checks. B passed **3/6** and **2/5**. The standalone Data selector chose correctly in **5/5** probes, compared with **1/5** for always choosing the first allowed tool. The Supervisor remains opt-in because its median latency and API cost were higher on the 63-turn run. [Cohorts, trade-offs and role diagnostics](docs/evaluation.md#model-backed-supervisor-evaluation) · [Per-turn scores](reports/public/financial-model-supervisor.json).

### Multi-turn development set · 2026-11-29

The frozen candidate passed **49/49** development turns, up from **28/49** on v5. Answer delivery rose from **36/43 to 43/43**, required numeric checks from **5/16 to 16/16**, and complete dialogues from **2/13 to 13/13**. Both necessary-clarification controls passed. The review found zero material financial or source errors, down from four.

| Answer quality / 100 | Initial run | Prior v5 | Frozen candidate |
| --- | ---: | ---: | ---: |
| Completeness | 62.8 | 73.5 | 100.0 |
| Truthfulness | 63.7 | 76.3 | 99.1 |
| Evidence faithfulness | 67.9 | 79.5 | 98.6 |
| Relevance | 56.7 | 64.2 | 89.8 |
| Clarity | 63.3 | 72.1 | 92.6 |

Scores use all 43 answerable turns, with zero credit for missing answers. The seven recovered answers added **16.3 points** to both completeness and relevance. Improvements on the 36 already-delivered turns added another **10.2 completeness points** and **9.3 relevance points**, on the same 43-turn denominator.

#### What changed in this iteration

| Change | What the paired traces show |
| --- | --- |
| Keep the confirmed comparison separate from the latest topic | Store the issuer, metric, fiscal year, restated basis and source reference. Revalidate the cited filing before using it. S01.T13 recovered the FY2024 restated segment baseline after an intervening consolidated-profit question, then calculated **$1,668 million**. [Comparison reuse](src/finrag/agent/comparison_reuse.py) |
| Look up published tables before planning a new search | Resolve named businesses against the filing catalog. Reuse an eligible cited table or make a bounded read of the same filing. D11 could bind AWS to Amazon and answer with segment sales and margins. D02.T02 reformatted two previously supported facts without a new research search. [Segment lookup](src/finrag/agent/published_segment.py) · [Formatting reuse](src/finrag/agent/presentation.py) |
| Calculate from verified rows | Check the metric, dated columns, units and accounting basis before Decimal arithmetic. D06.T02 used actual fiscal-year lengths of 364 and 371 days for inventory turnover. D12.T02 computed **9.56 percentage points** from unrounded inputs. [Inventory days](src/finrag/answering/inventory_days.py) · [Segment margin](src/finrag/answering/segment_margin.py) |
| Answer what the filings establish and state what is missing | Reuse the verified scope and return the disclosure boundary directly. D03.T03 explains why the two companies' revenue figures cannot establish market share. D09.T03 preserves the direct-customer shares while explaining why they cannot establish end use. Evidence-boundary passes rose from **2/6 to 6/6**. [Market share](src/finrag/agent/market_share.py) · [Customer disclosures](src/finrag/agent/customer_disclosure.py) |
| Isolate invalid reranker scores | Keep valid candidate grades when individual rows fail validation. D04.T01 quarantined two rows and still had the required segment table in context. Across the 20 turns with paired retrieval and context records, Top 80 and final exact source-span coverage held at **98.8%**. [Rerank validation](src/finrag/retrieval/rerank.py) |

The five-turn prompt-only pilot lowered relevance from 72 to 64 on that subset. It stayed outside the frozen candidate. The iteration then used saved traces to test source-bound routes and numerical checks before running all 13 dialogues in order. The combined run measures the candidate as a whole. The paired traces identify specific fixes, and exact score gains per component would require isolated comparisons. [Iteration log](specs/016-conversational-rag/tasks.md#conversation-evaluation-follow-up) · [Stage analysis and score breakdown](docs/conversation-results.zh-CN.md#提升来自哪里).

The warm-cache rerun used the published PostgreSQL index, 80 live vector searches, 40 cached rerank batches and 20 new DeepSeek calls. New usage cost **$0.09383** at conservative list rates. All five scores cleared the development threshold of 80. [Per-turn scores and stage data](reports/public/conversation49-candidate-live.json).

### Independent memory acceptance · 2026-11-30

The A/B attempted **44 of 48 scheduled turns**. A generation transport error interrupted one B dialogue. Both arms then completed the remaining three comparable dialogues, 18 turns each. A passed **14/16** answerable turns and B passed **15/16** under the same rubric. Each passed both clarification and disclosure-date controls. Relevance was **76.25/78.75** for A/B. B made **zero** summary calls because the history route rejected the old-correction request before archive access. The independent release gate remains open. [Denominators, results and offline Trace replay](docs/conversation-memory-evaluation.zh-CN.md#独立验收与离线复核).

### Single-turn end-to-end baseline (41 cases)

**Run: 2026-11-11; offline review: 2026-11-12. Provisional development results, pending human calibration.** All 41 cases were attempted; 38 produced answers and three failed at planner validation. These are canonical intents derived from **20 parent question families**, not 41 independent user queries or a held-out test. The 12 previously accepted pilot references were retained; the other 29 were agent-audited against source filings.

The set has 37 positive-evidence and four disclosure-only cases, 166 required evidence groups, 80 required facts and 75 distinct numeric checks applied 84 times. This evaluates the saved baseline snapshot. Later demo, budget and temporal-planner changes have **not** been rerun on the full set. Historical retrieval experiments below use different questions/labels and do not establish a score improvement.

| End-to-end measure | Result | Definition / denominator |
| --- | ---: | --- |
| Answer delivery | **38/41 (92.68%)** | Three planner failures remain in the attempted denominator |
| Strict task pass | **26/41 (63.41%)** | Required facts, numbers, boundaries and behavior pass with no material error; 12 reviewed failures + 3 execution failures |
| Required-fact completeness | **66/80 (82.50%)** | Correct = 1, partial = 0.5, missing/undelivered = 0 |
| Required numeric delivery and correctness | **70/84 (83.33%)** | 25 exact + 45 acceptable rounding; 6 omitted + 8 undelivered |
| Full citation support, asserted required facts | **61/65 (93.85%)** | Four partially supported; conditional on facts actually stated |
| Required citation delivery coverage | **61/73 (83.56%)** | Includes omissions/failures; seven analytical boundary facts are N/A; literal all-fact coverage is 61/80 (76.25%) |
| Material-error cases | **5/41** | Includes errors outside the predefined numeric checklist |
| Technical failure rate | **3/41 (7.32%)** | Planner scope-validation failures, not missing disclosures |

The 70/70 correct **mapped** required numeric checks are a conditional result, not 100% correctness of every number in the answers. The review separately caught an unchecked tenfold unit error.

| Whole-answer rubric (1–5) | Generated answers (n=38) | Delivery-adjusted (n=41) |
| --- | ---: | ---: |
| Completeness | 4.45 | 4.12 |
| Truthfulness | 4.32 | 4.00 |
| Faithfulness to supplied evidence | 4.32 | 4.00 |
| Relevance | 3.45 | 3.20 |
| Clarity | 3.34 | 3.10 |

Undelivered answers have N/A on the original rubric; the adjusted columns divide score sums by all 41 attempts, assigning zero delivery credit. The five dimensions are not averaged into an “accuracy” percentage.

| Evidence coverage diagnostic | Recorded positive-evidence cases (n=34) | Confirmed-coverage lower bound, all positive cases (n=37) |
| --- | ---: | ---: |
| Candidate pool | 93.15% | 85.60% |
| Coarse Top80 | 87.97% | 80.84% |
| Actual generation context | 78.55% | 72.18% |

Coverage is macro recall of required evidence groups, matched against actual source spans. The all-positive column gives zero confirmed coverage to the three pre-retrieval failures; four disclosure-only cases have N/A positive-evidence recall. Precision@k, MRR, nDCG and RAGAS Context Precision/Recall were **not measured**.

**Conditions and cost.** Real serial runs through the shared LangGraph runtime; DeepSeek Flash for planning/reranking/generation, Voyage 4-lite (1024D), HNSW dense Top20/job, RRF/interleaving, Top80 LLM reranking, 8K evidence / 24K input proxy-token caps. Hybrid, dedicated CrossEncoder, regrouping and deterministic calculations were disabled. Cost was **$0.91794642 total** (about $0.0224/attempt), under the approved $1.10 cap; 232 provider attempts, 194 logical LLM calls and 512 SQL attempts. Planner/rerank caches had zero hits; document vectors were reused. Request median was **25.13s**, empirical p95 **32.88s** in this serial sample, not a concurrency/load SLO. Costs are conservative list-price estimates, not invoices.

**Review method.** Read saved answers and the evidence actually delivered to the generator; fill the fixed five-dimension rubric and item verdicts in conversation; validate hashes, source quotations, attached citations, dates and Decimal numeric checks; aggregate offline. No paid Judge or RAGAS scoring ran. This is assisted review, not independent blind judging; semantic verdicts still require human calibration. [Rubric](specs/009-answer-evaluation/contracts/whole_answer_rubric.json) · [Evaluation methods](docs/evaluation.md) · [41-case references and data](data/evaluation/baseline41/README.md) · [Public summary, case scores and provenance hashes](reports/public/baseline41.json).

**What failed.** U06.02/.03/.06 stopped on planner scope validation. Material errors involved false missing-input claims (U02.04), business/segment comparability (U11.01/.03), quarterly versus annual operands (U15.07), and billion-to-亿 unit conversion (U19.02). U04.02 also lacked revenue inputs in the actual context. Lower stage recall is diagnostic; it does not by itself identify the cause of an answer error.

[Stage-by-stage analysis: what each change contributed, why it helped, regressions and missing ablations](docs/experiments.md#stage-contributions).

### Earlier retrieval experiments

The early five-chunk/28-combination study reached **86% frozen-test Recall@10**, but recovered all required evidence for only **1/5** cross-document questions. Later 20-question development comparisons used 225 evidence groups and identical per-question context budgets:

| 20-question retrieval comparison | Candidate recall | Top80 recall | Final-context recall | All evidence recovered |
| --- | ---: | ---: | ---: | ---: |
| Dense + LLM rerank | 94.47% | 80.95% | 67.66% | 4/20 |
| Dense + BM25 query replacement + LLM | 94.77% | 83.87% | 71.53% | 5/20 |
| Evidence-objective regrouping + LLM | 95.62% | 79.19% | 67.62% | 5/20 |
| Dense + dedicated CrossEncoder | 94.47% | 80.95% | 59.20% | 4/20 |

These are evidence-recall comparisons, **not answer-quality scores or concurrent A/B tests**. Each used 342 SQL searches, exact vector search, Top20/job, a Top80 reranking window, saved plans and some reused grades. Dense + LLM remains the default; the BM25 gain alone was not treated as generalization evidence. Full-pool reranking reached 71.45% with higher cost; a separate focused-query experiment reached 69.81%. Other arithmetic/answer follow-ups, regressions and ANN conditions are in [the experiment guide](docs/experiments.md) and [public experiment evidence](reports/public/experiments/README.md).

### Conversation foundation checks (offline)

The F7 fixed-receipt runner exercised **10 synthetic conversations / 39 planned turns**, including a 15-turn history, clarification, correction, source changes and fault injection. Behavior contracts passed **39/39 turns and 10/10 conversations**; five expected technical failures/cancellations stayed in the denominator, with **zero unexpected technical failures**. Real provider calls/cost: **0 / $0**. The full regression suite passed **220 tests**.

These are infrastructure checks, not financial answer-quality or memory-strategy scores. Simulated costs and cached-grade probes are labelled separately; measured savings and financial rubric scores are N/A. [Aggregate capability receipt](reports/public/conversation_foundation.json) · [Method, denominators and commands](docs/evaluation.md#conversation-foundation-contracts-f7).

## How requests and documents flow

The request route carries the conversation ID. A new conversation starts with an empty history.

```mermaid
flowchart TB
  request["Question"] --> mode{"Conversation ID?"}
  mode -->|"single turn"| runner["Shared research graph · agent/runner.py"]
  mode -->|"conversation"| history["Load session state and recent turns · serving/conversations.py"]
  history --> runner
  runner --> scope["Standalone scope check · agent/scope_gate.py"]
  scope -->|"out of scope"| done
  scope -->|"continue"| catalog["Filing catalog: retrieval/store.py · LiveStore.catalog"]
  subgraph workflow["agent/graph.py: LangGraph StateGraph"]
    catalog --> plan["Plan: DeepSeek intent and search tasks · agent/planner.py"]
    plan --> route{"Plan action"}
    route -->|"clarify / unavailable"| done["Return typed outcome"]
    route -->|"retrieve"| search["retrieve: retrieval/search.py"]
    search --> fusion["fusion: RRF + interleave"]
    fusion --> context["context: selection.py + rerank.py + evidence.py"]
    context --> gate{"Evidence available?"}
    gate -->|"no"| done
    gate -->|"retrieve-only"| done
    gate -->|"yes"| answer["answer: answering/generation.py"]
    gate -.->|"optional"| calc["answering/calculations.py"]
    calc -.-> answer
    answer --> validation["validate: structure / citation IDs; semantic support unverified"]
    validation --> done
  end
  control["agent/state.py + policy.py: request state and limits"] -.-> workflow
  done --> trace["Stream and replay the trace"]
  done -->|"conversation"| commit["Commit the turn and state · PostgreSQL"]
  pg[("PostgreSQL · finrag_live_ready: filings, chunks, vectors")] --> catalog
  pg --> search
  source["SEC HTML + filing metadata"] --> parse["ingestion/parse.py + chunk.py"]
  parse --> embedding["providers/voyage.py: document embeddings"]
  embedding --> publish["ingestion/publish.py: atomic publication"]
  publish --> pg
```

`serving.cli/api → serving.runtime.query → agent.runner → agent.graph → nodes → retrieval/answering`. Ingestion publishes into PostgreSQL separately. Nodes are workflow steps, not subagents. `evaluation/` now contains only current dataset/run/scoring utilities; retired `experiments/` and archive dependencies were removed.

The conversation entry reads application history through `serving/conversations.py` and prepares bounded memory in `agent/conversation.py`. The scoped research adapter uses `agent/conversation_planning.py` to resolve intent and produce search tasks in one planning operation. Reranking scores evidence after retrieval. See the [conversation foundation](#conversation-foundation-f0f7) for entry points and storage.

| Package | Important files |
| --- | --- |
| `agent` | `runner.py`: lifecycle; `graph.py`: edges; `nodes.py`: adapters; `state.py`: state; `policy.py`: limits; `planner.py`/`scope.py`: intent and filters |
| `ingestion` | `acquire.py`, `parse.py`, `chunk.py`, `publish.py`, `generalization.py`: source → published chunks |
| `retrieval` | `store.py`: SQL/ANN; `search.py`: jobs/RRF; `selection.py`: rerank/context; `rerank.py`: grades; `evidence.py`/`context.py`: source selection |
| `answering` | `generation.py`: cited answers and structure checks; `calculations.py`: disabled arithmetic experiment |
| `providers` / `core` | Paid API adapters, caches and one ledger / shared data models, settings, files and trace |
| `serving` | CLI/API, resource wiring, safe trace projection, code registry and static UI |
| `evaluation` | `__main__.py`: CLI; `run.py`: real requests; `answers.py`/`rubric.py`: answer scoring; `evidence.py`: span recall; `dataset.py`: accepted-data validation; `benchmark.py`: offline trace diagnosis/comparison |

Default: HNSW dense Top20/search → RRF/interleave → ≤512 candidates → Top80 LLM reranking → 8K evidence / 24K input. BM25, CrossEncoder and arithmetic remain optional. The graph is bounded; evidence re-querying, persistent checkpoints and multi-agent operation are not enabled. Evidence availability is not semantic correctness.

## Repository and source layout

```text
financial-report-rag/
├── src/finrag/       # Installable Python package / import finrag
│   ├── agent/       # LangGraph state, nodes, routing, planner and limits
│   ├── ingestion/   # Download, parse, chunk and publish atomically
│   ├── retrieval/   # SQL/ANN, fusion, reranking and context
│   ├── answering/   # Answers, citation checks and optional arithmetic
│   ├── providers/   # DeepSeek/Voyage, caches and shared billing
│   ├── core/        # Models, configuration, files and traces
│   ├── serving/     # CLI, API/SSE and Trace Studio UI
│   └── evaluation/  # Data checks, batch runs and offline scoring
├── configs/         # Active service, issuer and chunk settings
├── data/            # Sources, parsed data, caches and evaluation data
├── scripts/         # Six operational and dataset scripts
├── tests/           # Regression tests for current behavior
├── docs/            # Architecture, workflows, choices and findings
├── specs/           # Versioned requirements and plans
├── reports/         # Local reviews and public result summaries
└── logs/            # Local request traces; excluded from Git
```

`src/` is the source container; `finrag/` is the installable Python package. Keeping the package layer makes imports and installation explicit and keeps tests/data/scripts outside application code. `docs/` explains implementation; `specs/` records requirements and decisions by development increment. Their numbers do not represent parallel runtimes.

Use an activated Python 3.12 environment; its directory name does not affect runtime behavior. Credentials, environments, raw sources, caches and logs are excluded from Git. [Complete file responsibilities](docs/repository-layout.md). [Nodes, edges and runtime call chain](docs/repository-layout.md#langgraph节点边与模块怎么串起来).

## Setup and local demo

Python 3.12, PostgreSQL with pgvector, and DeepSeek/Voyage credentials are required for live queries. A fresh checkout does not include a populated database, raw filings, credentials or private run history. Follow [data and ingestion](docs/data-and-ingestion.md) to prepare the corpus; examples below run from the repository root.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.lock
cp .env.example .env
# Configure PostgreSQL, Voyage, DeepSeek and SEC User-Agent in the ignored .env.
# Prepare/publish the corpus using docs/data-and-ingestion.md.
python -m finrag.serving.cli serve --port 8000
```

Open **http://127.0.0.1:8000/**. No npm server/build is needed. Enter a question to see node state changes, timings, internal calls, code and citations. Analysis years belong in the question; **Advanced options → Information cutoff** defaults to today and only limits public disclosures. If no period is supplied, the plan states in-corpus coverage when reasonable or asks a material clarification. State exposes the scope and its basis.

Live requests may incur planning, embedding, LLM reranking, generation and bounded repair costs. The request cap is $0.15, including $0.04 answer headroom, with an additional configured cumulative stop, attempts/deadline and cancellation controls. Opening the UI, reading code or replaying available saved records makes no paid call. Historical traces missing state snapshots remain explicitly incomplete. [UI/module guide](docs/trace-explorer.md) · [Execution controls](docs/rag-agent-refactor.md#6-orchestrator与执行策略).

```bash
# In the activated environment:
python -m finrag.serving.cli query "比较 NVDA 和 AMD 的 FY2025 数据中心业务" --as-of 2026-11-08
```

## Every runtime and evaluation entry

The commands below use the activated environment. Query/run may spend API credit; dataset checks, packet preparation, judge-prompt export and scoring are offline. Argument names match the code.

| Entry | Input → output / purpose | Cost or writes |
| --- | --- | --- |
| `python -m finrag.serving.cli --help` | List runtime commands/options | None |
| `python -m finrag.serving.cli serve --port 8000` | Start browser UI/API/SSE/code viewer | No model call on startup |
| `python -m finrag.serving.cli query "question" --as-of 2026-11-08` | User request → cited answer + `logs/serving/` trace | Uncached APIs may cost money |
| Same query with `--retrieve-only` | Planner, retrieval, rerank and context; skip answer | Still potentially paid; not pure retrieval |
| `python -m finrag.serving.cli init` | Initialize selected service schema | Writes DB |
| `python -m finrag.serving.cli download` | Pinned `data/sources.jsonl` → local HTML | SEC network only |
| `python -m finrag.serving.cli ingest --html FILE --metadata META.json` | Trusted HTML/metadata → atomic publication | DB writes; new embeddings may be paid |
| `python -m finrag.serving.cli ann --kind hnsw` | Build selected ANN index; IVF also supported | DB/resources |
| `python -m finrag.serving.cli aliases --metadata configs/serving_company_aliases.json` | Register trusted issuer aliases | DB metadata only |
| `python -m finrag.ingestion.generalization download` | Download expansion manifest | SEC network only |
| Same module `prepare` / `publish` | Audit and estimate / explicitly publish | Prepare is offline; publish may be paid |
| `python -m finrag.evaluation --help` | List every evaluation command | None |
| `python -m finrag.evaluation check-data` | Verify compound release and intent draft | Offline/read-only |
| `python -m finrag.evaluation check-data --dataset compound` or `intents` | Verify one dataset | Offline/read-only |
| `python -m finrag.evaluation validate-set --dataset data/evaluation/pilot` | Verify accepted 33-case data and hashes | No DB/API |
| `python -m finrag.evaluation diagnose --help` / `compare --help` | Saved traces/imported reviews → stage/behavior/answer report and paired changes | Offline; absent traces/judgments do not pass |
| `python -m finrag.evaluation build-intents` | Parent references + split specs → 81-intent draft | Offline; writes draft only |
| `python -m finrag.evaluation run --ids U11 --out reports/current/new-run` | Query-only cases → current engine responses/traces | May spend APIs; existing ledger stop applies |
| `python -m finrag.evaluation prepare-judge --help` | Saved traces + gold → judge packets | Offline |
| `python -m finrag.evaluation export-judge --help` | Packets + rubric → reusable prompt JSON | Offline; does not call a judge |
| `python -m finrag.evaluation score --help` | Imported verdicts → scores/review | Offline |
| `python -m pytest -q` | Current regression suite | No paid API; DB tests opt-in |
| `FINRAG_INTEGRATION=1 python -m pytest tests/test_serving_database.py -q` | Disposable DB ingestion/ANN/graph checks | Temporary DB writes, no paid models |

`fr-rag-serve` and `fr-rag` alias the runtime module. [Ingestion metadata shape](docs/data-and-ingestion.md).

## Every retained script

| Script | Why it remains | Invocation / inputs and outputs |
| --- | --- | --- |
| `scripts/ingest_manifest.py` | Publish every filing in a trusted manifest | `python scripts/ingest_manifest.py --manifest data/sources.jsonl --companies configs/companies.json` inspects only; add `--publish` for DB publication and possibly paid embeddings |
| `scripts/inspect_database.sql` | Inspect filings/chunks/spans/vector dimensions/indexes | Open in pgAdmin Query Tool; read-only |
| `scripts/build_golden_v2.py` | Frozen reviewed 20-question recipe and validator; its established path is part of provenance | Prefer `python -m finrag.evaluation check-data --dataset compound`; direct `python scripts/build_golden_v2.py --check` is equivalent. Uses raw/processed sources and released authoring inputs |
| `scripts/build_golden_v3.py` | Construct the 81-intent development draft from those 20 questions | Prefer `python -m finrag.evaluation build-intents`; direct execution rebuilds, `--check` verifies. Reads parent specs + `split_specs.json`, writes draft artifacts |
| `scripts/check_publication.py` | Scan actual staged Git bytes for secrets/private paths/oversized artifacts | `python scripts/check_publication.py`; no staging, commit or push |
| `scripts/verify_public_evidence.py` | Recompute public historical metric arithmetic and check documentation links | `python scripts/verify_public_evidence.py`; no DB, raw large traces or model |

## Datasets and prompts

`golden_v2` is the reviewed **20-compound-question release**. `golden_v3` is the **81-intent derived draft**, pending review. These are annotation versions, not retrieval algorithms or fiscal years; neither is an independent production holdout. The two builders are actively needed for release verification and draft reconstruction. Their established filenames are retained for provenance; use `evaluation check-data/build-intents` for daily operation.

Within each dataset, `retrieval_queries.jsonl` is query-only input; `golden.jsonl`, `rubrics.jsonl`, `numeric_checks.jsonl` and reference answers are judge-only labels. Parent answer/label specs feed intent reconstruction. Small frozen v1 files, `configs/best.json`, `reports/test_release.json` and the two `review_v2` records are still read or hash-checked by the released builder; they do not control live search. Other authoring drafts were removed. [Dataset details](data/evaluation/README.md).

The top-level historical `prompts/` folder was deleted. Active prompts live next to the code that runs them: `agent/planner.py:PLANNER_PROMPT`, `retrieval/rerank.py:RERANK_PROMPT`, `answering/generation.py:ANSWER_PROMPT`; offline judge inputs are built by `evaluation/rubric.py:judge_inputs`. The five-dimension rubric is in `specs/009-answer-evaluation/contracts/whole_answer_rubric.json`. Never give reference answers/qrels to the live planner.

`reports/current/` retains compact existing answers/evidence/verdicts for local review. `reports/public/` contains sanitized summaries. Old driver code, synthetic benchmark programs and the whole archive were removed; historical scores remain descriptions of their original conditions, not currently replayable raw runs. Runtime, dataset validation and scoring need no archive.

For exact packet/export/score examples, see the [bilingual workflow](README.zh-CN.md#用已保存回答生成审核材料); each subcommand also supports `--help`.

## Conversation foundation (F0–F7)

The default query entry is single-turn. Enable localhost multi-turn with `--conversation-live` to use the same research graph, index and shared budget. Live turns use `finrag_conversations_live`. The separate `--conversation-mock` mode uses `finrag_conversations` and blocks provider requests.

| Component | Implementation / responsibility |
| --- | --- |
| State | `agent/state.py`: conversation revision/owner/scope provenance, immutable original messages, explicit set/clear scope patches, pending-clarification and evidence-reference contracts |
| Policy ports | `agent/conversation.py`: versioned `MemoryView`, `Resolution`, `RetrievalDecision`; raw message, standalone question and actual search queries stay separate |
| Persistence | `serving/conversations.py`: three application tables in `finrag_conversations`; ordered, paginated history and atomic terminal commits. Separate checkpoint-owned tables hold IDs/progress only |
| Workflow | Durable admission → compact ConversationGraph `prepare → execute_turn` → one terminal commit. `ExistingTurnExecutor` passes a prevalidated plan or scoped conversation context to the inner TurnGraph with shared trace and run control |
| Recovery | Same idempotency key/payload returns the existing receipt; a changed payload, stale revision or second active turn is rejected. Completed history survives restart. Interrupted execution requires explicit operator handling; unknown billing blocks new turns until reconciled, and checkpoints never auto-replay calls |

Setup is explicit; web startup performs no conversation DDL. Use the active Python environment:

```bash
python -m finrag.serving.cli conversation-db --live --action setup
python -m finrag.serving.cli serve --conversation-live --port 8001

python -m finrag.serving.cli conversation-db --action plan     # read-only, no DDL
python -m finrag.serving.cli conversation-db --action setup    # explicit schema/checkpointer setup
python -m finrag.serving.cli conversation-db --action inspect  # actual schema/migration versions
python -m pytest tests/test_conversation_state.py -q
# Run the free mock UI; no real model/client construction:
python -m finrag.serving.cli serve --port 8001 --conversation-mock
FINRAG_CONVERSATION_INTEGRATION=1 python -m pytest tests/test_conversation_repository.py -q
```

Database tests create/drop only their UUID-named disposable schemas, prohibit provider HTTP, and use temporary simulated ledgers. They cover subprocess restart, isolation, concurrent duplicate submission, transaction rollback, lease fencing, cancellation/deadline, unknown billing and commit failure. The default application schema is explicitly initialized locally. Browser demo conversations use synthetic messages only; private turn traces stay under ignored `logs/conversations/`. PostgreSQL checkpointer `3.2.1` and pool `3.3.1` are additive pinned dependencies; existing LangGraph/checkpoint/psycopg versions are unchanged.

F4–F6 now include pending clarification confirmation/correction/topic-switch handling, deterministic source identity/hash/span/date/scope checks, bounded gap/merge/citation ports, local ownership/admission/cancel/SSE endpoints and a conversation UI. Semantic relevance and routing remain declared fixtures; actual memory compression/rewrite/retrieval policies remain future experiments. No model, compression policy, TopK or retrieval/generation default is selected by these fixtures. Open `http://127.0.0.1:8001/` and choose **运行四轮示例**: clarification → FY2024 confirmation/retrieval → evidence-only formatting → FY2025 gap retrieval. Step tabs show actual input/output/state, time and source locations; skipped retrieval is explicit. Reload/replay are reads, never a new execution. Only the declared synthetic scenarios are supported; other input reports the mock boundary. This does not measure financial-answer quality or real cost savings.

`serving/conversation_api.py` owns browser-owner cookies, bounded create/list/history/turn/stream/cancel endpoints and private trace reads. `agent/conversation_evidence.py` owns source validity, gap bounds and citation remapping; its read-only `PublishedSourceReader` adapter targets LiveStore but is not enabled in the mock page. `agent/conversation_mock.py` contains the labelled fixture receipts. `static/conversation.html`, `css/conversation.css` and `js/conversation.js` reuse the existing UI DOM/SSE utilities.

See [spec and acceptance tasks](specs/016-conversational-rag/tasks.md).

## Validation and next steps

```bash
python -m pip install -r requirements-evaluation.lock
python -m pytest -q
python scripts/verify_public_evidence.py
ruff check src tests
# Requires prepared local source data:
python -m finrag.evaluation check-data
# Explicit disposable DB fixtures; no paid model calls:
FINRAG_INTEGRATION=1 python -m pytest tests/test_serving_database.py -q
```

The [33-case pilot](data/evaluation/pilot/README.md) covers canonical/raw-mock pairs, boundaries and clarifications. The next memory changes target three reproduced failures: invalid history-route fields, continuation with unresolved clarification, and answer status affected by unrequested analysis. Use the recorded turns for regression and reserve fresh dialogue families for the next acceptance run. Measure cold-cache cost separately. [Conversational RAG spec](specs/016-conversational-rag/spec.md) · [Implementation and evaluation plan](specs/016-conversational-rag/plan.md).

[Architecture](docs/architecture.md) · [Ingestion](docs/data-and-ingestion.md) · [Evaluation methods](docs/evaluation.md) · [Workflow explorer](docs/trace-explorer.md)

## Development/generated directories

`.github/` contains CI; `.specify/` and `.agents/skills/` support Spec Kit development and are not runtime tools. `specs/` records requirements/acceptance (009: evaluation, 010: dataset, 012: agent, 014: explorer, 015: temporal scope). Virtual environment directories (for example `.venv/`) are local and ignored; their names do not affect package imports. `.pytest_cache/`, `.ruff_cache/`, `__pycache__/` and `src/*.egg-info/` are generated test/lint/bytecode/package metadata, not handwritten components. `.git/` is history; `.gitignore` excludes private/generated files. `.env` stores local secrets and `.env.example` is the public template. `pyproject.toml` defines packaging/entrypoints; the two lock files separate runtime and full evaluation dependencies. Development conventions and data licensing are described below. AGENTS.md is ignored local developer guidance.

`__init__.py` marks a package; `evaluation/__main__.py` implements the module command. Other application files are called by graph nodes/services rather than executed individually.

## Development and contributions

Start with [development](docs/development.md) and the relevant feature in `specs/`. Keep runtime inputs separate from evaluation labels, retain source and period metadata, and add regression checks when behavior changes. Preserve frozen labels and experiment controls.

Run the tests and `python scripts/check_publication.py` after staging changes. Database checks are opt-in; paid API runs require an explicit budget. Keep credentials, caches and full local responses out of commits. For retrieval changes, report the data split, fixed budgets, candidate/Top80/context recall and regressions. For generation, assess answer completeness, numerical correctness and citation support separately from output-format checks.

## Data and licensing

Filings come from SEC EDGAR; source manifests retain filing URLs and checksums. Company disclosures and third-party statements are not original research by this project. The PageIndex helper was removed with the retired tree-retrieval experiments; historical versions retain its upstream provenance and license notices.

No project-wide license has been selected. Public visibility alone does not grant a license to all repository material; third-party components retain their own terms.
