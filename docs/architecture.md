# Architecture and implementation map

[Design decisions and experiments (中文)](architecture-decisions.zh-CN.md) · [Evaluation results](evaluation.md)

## Default conversation · December 16, 2026

`fr-rag-serve serve` launches the live multi-turn app with **Supervisor D**. The [launcher](../src/finrag/serving/cli.py) selects `supervisor`, bounded planning, window memory, `synthesis="evidence"` and the Terra adapter. The [profile](../configs/conversation-memory-evaluation.json) supplies index and request limits. Selecting the JSON alone does not select an orchestration mode or chat provider. Programmatic factories retain explicit compatibility settings for old experiments.

```mermaid
flowchart TD
  U["Question + session"] --> S["Supervisor · resolve scope and assign tasks"]
  S -->|facts or calculations| D["Data · verify inputs and compute"]
  S -->|disclosures| R["Research · retrieve and rerank passages"]
  S -->|unclear or out of scope| L["Clarify or state limits"]
  D --> V["Supervisor · verify worker results"]
  V -->|explanation depends on the result| R
  R -->|passages and sources| V
  V -->|supported explanation| W["Supervisor · write from evidence"]
  W --> C["Check claims, scope and citations"]
  C --> F["Deliver verified answer or mark gaps"]
  V -->|numbers only or missing evidence| F
  F --> P[("PostgreSQL · commit turn")]
  L --> P
```

| Boundary | What crosses it | Implementation |
| --- | --- | --- |
| Session → Supervisor | Current message, two recent committed turns, confirmed context and scoped older references. A disclosure cutoff constrains the reports available. | [Session adapter](../src/finrag/serving/conversation_api.py), [short dialogue](../src/finrag/financial/short_dialogue.py) |
| Supervisor → workers | Resolve the requested output, bind issuers, periods and filings, then validate ownership and ordering. Clarification can end the turn before dispatch. | [Staged planning](../src/finrag/financial/staged.py), [dispatch](../src/finrag/financial/workflow.py) |
| Data → Supervisor | Verified values or missing inputs with source records. The financial tools control the operations, units and precision. | [Fact store](../src/finrag/financial/store.py), [tools](../src/finrag/financial/tools.py) |
| Research → Supervisor | Scoped passages, source identifiers and the authorized plan. Dense HNSW Top 20 per search, up to 512 unique candidates, up to 80 for LLM reranking, 8k evidence within 24k prompt tokens. | [Research graph](../src/finrag/agent/graph.py) |
| Supervisor → session | Authorize dependent research after checking the calculation. Write from passages and verified facts. For a supported mixed question, allow one repair before returning checked numbers with an explicit gap. | [Synthesis](../src/finrag/financial/synthesis.py), [claim checks](../src/finrag/financial/claim_validation.py), [controller](../src/finrag/financial/workflow.py) |

The graph has no standalone Join node. `financial_join` is a trace label inside Supervisor finalization. The default path skips the Critic. In the [current comparison](evaluation.md), D receives original passages and B receives a Research draft. Earlier routing experiments used different arm names.

## Research path and supporting services

The standalone Research engine and the Research worker use the bounded LangGraph StateGraph in `agent/graph.py`. `serving/runtime.py` adapts single-query calls. PostgreSQL stores sources, indexes, facts and conversation history. The standalone command and `serve --single` retain the DeepSeek profile. In B and D, OpenAI GPT-5.6 Terra handles model calls including reranking. Voyage embeds retrieval queries.

The [writer](../src/finrag/answering/generation.py) checks evidence scope for each issuer. If a repair still crosses issuers, only unchanged, independently supported sections can survive. The response identifies the missing issuer and remains partial. When the planner identifies a subannual turning point, the writer requires a cited excerpt for the named series and period. This check depends on the planner flag and cannot establish that a quotation entails the conclusion.

The standard writer receives the complete plan, including search expansions. A paired test on archived inputs found no relevance gain from hiding those hints and changing issuer instructions. This alternative is only available to an explicit Python experiment via `generate_answer(..., experimental_writer=True)`. The serving paths keep the original requests. Shared writing plans and delegated explanations have their own input contracts.

Issuer scope controls which evidence a section may cite. Both variants record the affected need IDs and out-of-scope citation IDs under `generation.attempts[].issuer_conflicts`. Only the experimental prompt sends these IDs to the model on repair. The validator still checks the entire response. A matching citation ID establishes provenance only, so factual support and relevance still need review.

For a local server, `/livez` reports process liveness. [Readiness](../src/finrag/serving/readiness.py) at `/readyz` checks dependencies for the selected mode, including PostgreSQL conversation tables, published retrieval data, financial facts when enabled and room for one capped request. It checks credentials only for presence. `/readiness` reports the effective budget separately. A read-only probe waits up to 200 ms for the ledger lock and fails closed on contention. Set at most one local server limit. `FINRAG_SERVING_PROJECT_LIMIT_USD` uses the entire ledger. `FINRAG_SERVING_DEEPSEEK_LIMIT_USD` counts only the DeepSeek account. Neither setting changes uploaded profiles, per-request limits or evaluation caps. The HTTP client cannot select the funding account.

Conversation commits keep the revision, outcome, billing and retry record even when execution fails. A failed scope change does not update the active scope or dismiss a pending clarification. Plain questions can still supply user intent. A user-defined formula can be rechecked for a fresh calculation, but failed evidence cannot support a later answer. The commit event captures its own transaction's state. The conversation API can show a newer revision when another turn has already completed.

After restoring conversations, run the [read-only state verification](development.md#verify-restored-conversations) before reopening traffic. It applies the same state transitions as terminal commits to saved receipts. Pending work and billing uncertainty block this check even if a trusted snapshot matches.

Before switching to a new publication, run the [read-only release audit](data-and-ingestion.md#verify-a-publication). Readiness checks availability. The release audit checks the archived filings, chunk signatures, BM25 postings and document frequencies in one database snapshot. Provide the trusted source manifests to check coverage and record a vector digest. Supply that digest again after restoration to verify the chunk-to-vector mapping.

A trusted evaluation runner can select `Budget(..., account="openai")` or `account="deepseek"` with explicit cumulative and batch limits. Each reservation records its funding account, including retrieval calls and temporary answer allowances. Settlements follow the reservation ID. Legacy OpenAI requests count against OpenAI. Legacy DeepSeek, unassigned embedding and policy reservations count against DeepSeek. Batch caps and emergency stops still apply across the ledger. Local usage estimates exclude untracked activity, credits and cache discounts.

For the exact node/edge definitions and how `runner.py`, `graph.py` and `nodes.py` connect to retrieval, see the [workflow code guide](repository-layout.md#langgraph节点边与模块怎么串起来).

The [historical runtime proposal](rag-agent-refactor.md) describes a typed-state, bounded LangGraph migration and its dependency/replay gates. The equivalent migration is implemented; evidence-driven follow-up remains planned.

```mermaid
flowchart TB
    subgraph Ingestion["Trusted CLI ingestion"]
        SEC["SEC HTML + filing/company metadata"] --> Preflight["SHA256 / immutable source preflight; unchanged skips embedding"]
        Preflight --> Parse["lxml: paragraphs, tables, DOM locators, character offsets"]
        Parse --> Chunk["Structure chunks: 512 proxy tokens / overlap 64; long-table preservation"]
        Chunk --> Coverage["Parsed-source coverage guard before paid embedding"]
        Coverage --> Embed["Voyage 4-lite: document role / 1024 dimensions / cache / shared billing"]
        Embed --> Publish["Atomic document publication: sources, chunks, vectors, BM25 postings/statistics"]
    end
    Publish --> PG[("PostgreSQL + pgvector")]
    User["CLI / local browser / API: question, background, confirmed scope, as_of"] --> Planner["Research QueryPlan: needs, tasks, company/report FY, retrieval queries"]
    PG --> Catalog["Published catalog + registered aliases"]
    Catalog --> Planner
    Planner --> Guard["agent/scope.py + validate_plan: alias binding, per-company FY, typed confirmation"]
    Guard --> Decision{"retrieve / clarify / insufficient"}
    Decision -->|retrieve| QueryEmb["Voyage query-role embeddings"]
    Decision -->|other| Response["Answer / clarification / missing evidence / typed error"]
    QueryEmb --> Recall["Per query × company/FY: dense Top20; default HNSW cosine"]
    PG --> Recall
    Hybrid["Optional: BM25 replaces second dense variant, same SQL budget"] --> Recall
    Recall --> Fusion["Variant RRF c=60; task/company-FY interleave; retain ≤512"]
    Fusion --> Shortlist["Top80 coarse shortlist"]
    Shortlist --> Rerank["Default: LLM source-line relevance; optional Voyage CrossEncoder"]
    Rerank --> Context["Source-span dedup + small-table expansion; ≤30 items / 8K evidence / 24K serialized input"]
    Context --> Generate["Research need-aligned answer; citation ID and output structure checks"]
    Context -.-> Calc["Opt-in pilot: evidence operands + bounded Decimal arithmetic"]
    Calc -.-> Generate
    Generate --> Response
    Response --> Trace["Local stage trace, source spans, model usage and cost ledger"]
    Trace -.-> Explorer["Same FastAPI service: actual stage SSE + safe history projection; interactive trace UI"]
    Trace -.-> Eval["Offline evaluation loads gold only after evidence selection"]
```

## Runtime choices for standalone Research

| Component | Current default | Implementation |
| --- | --- | --- |
| Public input contract | `question`, required `as_of`, bounded `reading_context`, typed `confirmed_context` dictionary | `agent/planner.py: Request` |
| Planner | DeepSeek `deepseek-flash`, JSON schema with specific field/type repair feedback; ≤16 needs / 4 tasks / 2 queries per task; one repair | `agent/planner.py: plan_request` |
| Scope | Catalog aliases and confirmed metadata; explicit FY associations and exclusions per company | `agent/scope.py`, `agent/planner.py: validate_plan` |
| Retrieval | HNSW cosine, ef_search=100, iterative strict order, scan cap=20,000; Top20 per job; transaction-local JIT off | `retrieval/store.py: search` |
| SQL/resource bounds | ≤12 company/report-year groups per task; ≤192 actual search attempts including retries; SQL timeout 5s/attempt; one timeout recovery slot per request, no user-cancel retry | `configs/serving.json`, `retrieval/store.py` |
| Coarse fusion | RRF c=60 plus group/task interleave, ≤512 candidates, Top80 shortlist | `retrieval/search.py: rank_records` |
| Keyword alternative | PostgreSQL BM25 postings; one lexical job replaces the second dense job | `retrieval/lexical.py`, `retrieval/store.py` |
| Reranker | LLM 0–4 grades, need IDs and source-line bounds; batches ≤32 candidates. Invalid candidate rows are isolated before context admission. | `retrieval/rerank.py`, `retrieval/selection.py` |
| Dedicated reranker | Optional `rerank-3-lite` query/document joint scoring; not embedding similarity | `providers/voyage.py: CrossEncoder` |
| Context | Original spans, overlap dedup and bounded table expansion; 8K/24K proxy-token caps | `retrieval/evidence.py`, `retrieval/context.py` |
| Answer | Supported/partial/missing per need; one structural repair with the preceding response and typed feedback; no automatic semantic acceptance | `answering/generation.py` |
| Arithmetic preparation | Opt-in (`calculation_tool=false` by default): one model call selects ≤32 source-anchored values/expressions; bounded Decimal execution, no arbitrary code. Literal/sign checks do not certify metric, period or unit selection | `answering/calculations.py`, `serving/runtime.py` |
| API | Localhost FastAPI, ≤2 in-flight requests, admission before worker dispatch | `serving/api.py` |
| Query UI | Static HTML/CSS/JS, actual stage SSE, read-only history; shared pipeline/budget | `serving/static/`, `serving/explorer.py` ([details](trace-explorer.md)) |
| Cost/trace | Persistent reservations; unknown billing stays reserved; no blind paid retry | `providers/llm.py`, `core/tracing.py` |

`cl100k_base` counts are a budget proxy, not the providers' billing tokenizer. Default retrieval is dense multi-query plus LLM reranking; retired rule-based hybrid controls have been removed from the source tree.

## Financial tool and Supervisor candidates

Historical routing study. The labels below predate the direct-writing comparison.

| Mode | Execution |
| --- | --- |
| A · existing | Keep the current conversational research executor. Use the frozen configuration when comparing with the earlier development runs. |
| B · `--financial-workflow tools` | Use the current executor with a typed Data tool for recognized consolidated annual requests. For mixed requests, pass the original question to the existing research path and join the verified financial result. |
| C · historical Supervisor | Use a model-backed Supervisor and the same source-backed tools. The Supervisor plans, validates assignments, schedules the workers, and delivers their verified results. |

### Supervisor and worker ownership

[SupervisorResponse](../src/finrag/financial/supervisor_skill.py) defines the planner output. The model fills the ordinary conversation fields and must return `data` as an assignment or explicit `null`. Research can take over only with a valid retrieval plan. The [workflow](../src/finrag/financial/workflow.py) validates the split before dispatch.

| Field | Model decision | Runtime check |
| --- | --- | --- |
| `tool.metric` | Annual value to compute, such as `net_margin` | Match the numeric request to a supported consolidated definition. The dedicated inventory-days tool omits this field. |
| `tool.operation`, `tool.targets` | One operation and ordered issuer/fact-year pairs | Check ordering, periods and units. Bind the source filing and cutoff separately. |
| `need_ids` | Numeric results owned by Data | Reject unknown IDs, repeated ownership and explanations. Research receives only the remaining needs and their eligible sources. |
| `research_depends_on_data` | Whether interpretation depends on the result | Check task dependencies and conditional comparisons before scheduling. |
| Filing IDs, scale, amounts, citations and status | No model authority | The application binds sources and units. Data returns a receipt. The Supervisor verifies it per need. |

For example, a request for average annual revenue and supply risks has one Data task and one independent Research task. Explaining the larger of two calculated changes requires the comparison first. An exclusive FY2025 10-K instruction restricts eligible documents, including before dense and keyword retrieval. It creates no extra explanation task.

For follow-up calculations, the current message defines the deliverable. The previous turn can supply the metric, unit and filing. Both the standby plan and final dispatch validate the same server-side history, including after a cache hit or a repair. The optional `execution.prior_filing_quote` quotes a request to reuse the previous filing. The Supervisor checks the quote, turn ID, issuer, edition and cutoff. Data and Research receive the resulting document constraint. Research checks the returned citations against it before delivery. A missing or conflicting source cannot expand retrieval to every filing. The model supplies the interpretation of a colloquial request, so a valid quote alone cannot prove intent.

The Supervisor shares one repair allowance across planning checks. Invalid task dependencies or an incomplete retrieval plan can request a corrected assignment. The corrected plan must pass the same filing, cutoff and ownership checks. If a mixed assignment has conflicting business scopes, a bounded review can classify the quoted needs only when the numeric and explanatory requests are separable and fully grounded in this turn. It cannot change a target, introduce an issuer or supply a value. Trace records the repair trigger and assignment source.

The reader still accepts historical proposals. Trace distinguishes `assigned`, `declined`, `omitted` and `invalid` under `financial_plan.planning.data_field`. The annual recovery step runs only on omission or a repeated metric in the operation field. The literal request must establish a unique supported calculation consistent with the intent. Conflicting scopes, unsupported formulas or separate explanation requests prevent this recovery. The result goes through the normal delegation checks. See the [offline replay](evaluation.md#worker-ownership-replay).

**Annual Data contract, December 13, 2026.** The Supervisor proposes one metric, ordered company/year targets and an operation. Data validates the requested outputs and compiles two bounded layers. For example, annual growth in free cash flow requires four filed amounts, two annual subtractions and a growth calculation on the resulting values.

| Boundary | Input and result | Implementation |
| --- | --- | --- |
| Supervisor → Data | Resolve issuer, period, filing, history and need ownership. Preserve explicit source and unit constraints. | [validate_delegation](../src/finrag/financial/supervisor_skill.py) |
| Data plan | Each need identifies a metric, ordered targets, operation, output unit, filing pins and whether annual values or the final result are required. Legacy formula proposals remain readable. | [project_delivery](../src/finrag/financial/delivery.py) |
| Data execution | Read the source metrics for up to six targets together. Compute filed amounts, gross margin, net margin or the specified cash flow proxy. Apply one outer operation per group using unrounded Decimal inputs. | [compile_calculation and execute_tool](../src/finrag/financial/tools.py) |
| Supervisor delivery | Recompute from source facts, check the authorized assignment, match each need and verify the signed output and citations. Trace records the calculation groups, inputs, formulas, direction, source anchors and delivery status. | [run_data, review and join](../src/finrag/financial/workflow.py) |

The [delivery contract](../src/finrag/financial/delivery.py) distinguishes annual values, derived results and the ordering of two issuers. An internal calculation can establish which amount is lower without adding the difference to the answer. For example, two growth rates can share a tool call while only one company shows both annual inputs. Each result keeps its own citations. In the `financial_join` trace, `data_outputs` records the requested outputs by need, `data_deliveries` records fulfillment and `display_filtered` indicates whether the Supervisor removed any unverified lines. Missing lines can reduce fulfillment even when nothing was removed.

Monetary differences preserve operand order. Growth requires consecutive annual values for one company and a positive prior amount. A rate spread uses percentage points. Arithmetic means require all requested annual values for one company and weight them equally. The planner cannot submit SQL or executable expressions. Multi-stage forecasts, arbitrary formula chains and weighted averages remain outside this contract. Inventory days still use the existing dedicated tool. [Offline composition results](evaluation.md#annual-calculation-composition).

The Supervisor binds each numeric request to its issuer, metric, fiscal period, filing, unit and operation. It resolves equivalent labels and explicit exclusions before validation. Annual growth uses a separate consecutive-year pair for each issuer. Trace records why a proposal was accepted or declined. A missing fact can fall back to Research within the specified filing. The Supervisor records the actual source of delivery and checks the operands. It can restore a literal definition or a uniquely supported causal sentence from eligible evidence, with its citation. Ambiguous attributions remain unresolved. See [validation regression](evaluation.md#supervisor-validation-regression).

For independent single-issuer Research with multiple grounded needs, [research_writer_plan](../src/finrag/agent/conversation_planning.py) separates the requested fact years from the reports used as sources. It marks literal user requests and verified history context while retaining all IDs. [Generation](../src/finrag/answering/generation.py) can link several supported IDs to one cited section. A partial request may include supporting history, with the gap preserved on every linked row. Separate incomplete requests need separate gaps. The API keeps one structured row per need. The user sees each passage once. The trace exposes the mapping under `generation.presentation_audit`. Unresolved dependencies, ambiguous anchors, explicit comparison state, calculation modes and mixed explanation tasks retain their existing paths.

All modes use the same conversation repository, filing sources, retrieval settings and request limits. The Supervisor preserves verified Data assignments and checks eligible conversation evidence before calling the planning model. A fully supported follow-up can return a cited result immediately. For a Research-only request, the Supervisor can revalidate an exact cached plan against the current scope and catalog. On a cache miss, one model call proposes the Research plan and any Data assignment. Research executes the validated plan it receives. A rejected proposal uses an eligible existing plan or a verified tool assignment when available. Otherwise the turn returns a typed planning failure. Clarification, disclosure-date and saved-basis paths retain their existing session contracts. [Supervisor graph](../src/finrag/financial/workflow.py) · [Planning and task contract](../src/finrag/financial/supervisor_skill.py).

When the user asks to rank two consolidated amounts for the same fiscal label, the Supervisor can turn the proposed pair lookup into a verified difference. For a conditional explanation, Data runs first. Review checks both operands before limiting the Research task and its allowed citations to the selected issuer. A tie does not select an issuer. The final conversation state retains both companies. A completed explanation can also record which member of the verified pair it covered. Follow-ups can use this subject without treating the previous answer as a source of amounts. Independent disclosures can still run in parallel with Data. A reference to the same filing within the opening message requires a unique eligible filing for the stated issuer and year. [Mixed dispatch regression](evaluation.md#mixed-dispatch-regression).

```mermaid
flowchart TD
    U[Request and session scope] --> P[Supervisor plan and validation]
    P -->|Verified history fully answers the request| F[Response and session commit]
    P -->|Missing conversational definition| H[Verify one history anchor]
    H -->|Verified once| P
    H -->|Missing or ambiguous| F
    P -->|Validated task assignment| S[Supervisor dispatch]
    S --> D[Data Worker]
    S -->|Independent or research only| R[Research Worker]
    D --> V[Supervisor]
    R --> V
    V -->|Depends on verified Data| R
    V -->|Optional review once| C[Critic]
    C -->|Advisory feedback| V
    V -->|Verify and finalize| F
```

Both planning paths use [the same controller](../src/finrag/financial/workflow.py). LangGraph waits for independent workers on the incoming edge. A dependent request returns to the Supervisor for validation before Research runs. Only the Supervisor publishes the result. The historical `financial_join` trace label and `join` scoring field refer to that final check. There is no separate Join node.

The [shared delivery contract](../src/finrag/financial/synthesis.py) freezes the question, eligible prior questions, approved scope, verified results and operands, Research draft and every admitted passage. Python experiments can set `FinancialTurnExecutor(..., supervised=True, synthesis="direct")` or `synthesis="critic"`. Both use the same explanation writer. Review adds at most one advisory call before writing. The numerical renderer is unchanged. Only complete Data and a single checked filing and explanation objective qualify. Other requests keep the established delivery path. Invalid feedback is ignored. Invalid writer output falls back to the original checked worker path. The live launcher selects `direct`. The low-level constructor retains `legacy` for explicit experiments.

The Supervisor can request a history lookup in `execution.history`. The request must quote the current message and identify the issuer, topic and missing field. The runtime checks the session, turn order and corrections. The optional window policy checks recent turns. Older excerpts require summary mode. Without a configured history reader, a lookup ends in clarification. A verified anchor permits one continuation by the same planner. A missing, invalid or repeated request ends in clarification. Filing editions and conversation history are separate decisions.

For a mixed request, search terms can expand beyond the user's wording. The Writer receives the quoted explanation objective and its focus, alongside the other requested outputs. Data owns the assigned calculations. Research supplies the supporting evidence and necessary qualifications. The Supervisor checks coverage and citations. [Memory and Writer tests](../tests/test_supervisor_memory.py)

For independent assignments, Data and Research start together and the Supervisor joins their results. For dependent assignments, the Data receipt is reviewed before Research starts. The dispatch trace records task IDs, covered need IDs and dependencies.

| Node | Reads | Writes |
| --- | --- | --- |
| `plan` | Current turn, confirmed scope, cutoff, eligible history, filing catalog and available tools | A source-verified result or a validated plan with need ownership, history sources and the planning decision. |
| `dispatch` | `SupervisorPlan` and eligible filing catalog | Route, serial or parallel schedule, dependency fields, and any fully scoped independent Research instruction. |
| `data` | Task ID, typed tool, targets and scope; when needed, the quoted objective and two verified operations | Validated operation and receipt with Decimal results, source operands, gaps or dependency error. |
| `supervisor` on Data return | Plan and Data receipt | Supervisor checks the receipt against the assignment, records the verified result, and prepares a scoped Research plan when an explanation is still required. A missing indexed fact can use the existing RAG fallback. An unverified inventory-days calculation reports insufficient evidence. |
| `research` | Task ID, scoped questions, authorized companies, dates and source limits; verified Data scope if needed | Findings keyed by need ID, evidence references, limits and outcome. The existing RAG graph runs the validated plan. |
| `critic` (optional) | Same checked evidence snapshot as the writer | One advisory decision with scoped references. No answer or memory mutation. |
| `supervisor` on completion | Verified Data receipt, Research result and evidence, required outputs | One `TurnResult` and delivery audit. The Supervisor checks citation scope and coverage per required explanation and renders each financial result once. |

The Supervisor can link a single explicitly requested arithmetic comparison to the tasks supplying both operands. The repaired plan passes the same scope and coverage checks before dispatch. Gross-margin spreads use the two unrounded ratios. A same-company change uses newer minus older. A peer spread uses the ordered targets and names the higher issuer and both fiscal periods in the rendered answer.

Current-turn units constrain tool selection before the Data worker sees the choices. A prior question can supply company and period context. It cannot override an explicit switch between a percentage and an amount. The Supervisor accepts only the primary dispatch or a vetted alternate with the approved delivery records. An unauthorized selection cannot supply a result.

The Supervisor passes a Data delivery record for each delegated need. Each record carries the canonical metric, fact-year targets, operation, display unit and eligible filing IDs and accessions. An explicit filing or a verified reference to the filing used by the selected prior turn takes precedence over the requested fact year. Data can read a prior-year column in that filing without changing the source. The receipt contains the actual operands, and `review_data` recomputes the result within the assigned filing scope. The Supervisor checks the operand metrics, issuer, fact year, document and accession, unit and operation per need. Only matching rows reach the answer or a dependent Research task. Percentage-point changes and issuer comparisons require their own verified result. A tool alternate must pass the same need checks before the selector can see it. [Delivery contract](../src/finrag/financial/delivery.py) · [Offline comparison](evaluation.md#offline-replay-of-the-data-delivery-contract).

Both workers resolve filing restrictions through `SourceConstraint` in `agent/scope.py`. For example, the FY2025 Form 10-K can supply two earlier comparison years. Those years select facts within the report. They do not authorize additional filings or its amendment. Data checks the allowed document IDs before calculation. Research intersects them with each search job and checks returned chunks. A handoff can narrow the set even when a rewritten question omits the source qualifier. An empty restricted set blocks the read. Trace records the cutoff, filing dates, forms, report years and IDs.

The older financial Supervisor requests an `execution` object in its existing planning call. The [planner](../src/finrag/financial/supervisor_skill.py) proposes filing preferences, user quotes, requested values, a reason for any refusal and the focus of individual explanations. A dependency on a computed result forces serial execution. The [metric registry](../src/finrag/financial/tools.py) supplies the available formulas and operations to the prompt and the executor. The model cannot authorize a source or supply a calculated amount. The reader retains a compatibility path for replies without this object. Trace distinguishes typed and legacy proposals, rejected assignments and verified operations.

A cached Research plan without version preferences cannot skip planning when several editions are eligible. For a verbal edition choice, `semantic_version_documents` in the source trace identifies filings that rely on the Supervisor's interpretation. A valid source quote and filing ID alone cannot prove that interpretation.

The Supervisor checks citations and scope. For a narrow request for drivers or named entities, it can remove background after finding direct support. It preserves qualifications and keeps all distinct verified sentences when the structured plan specifies no narrow focus. A typed refusal before retrieval uses a fixed message for its reason code. It cannot claim a filing lacks a disclosure.

For narrow accounting questions with sufficient admitted evidence, the Supervisor's Research path can render a verified statement comparison without a Writer call. It checks signed prior-year profit before discussing conventional growth, reconciles profit to operating cash using a complete section, and computes signed inventory-component changes from dated footnote columns. The mixed inventory result reaches the answer only when the Supervisor matches both totals and dates to Data's receipt. Other questions use the existing Writer path. [Source checks](../src/finrag/financial/accounting_answers.py) · [Paired replay](evaluation.md#offline-replay-of-verified-accounting-explanations).

The Supervisor can resolve a consolidated annual lookup directly when the user explicitly permits a preceding fiscal year or changes the cutoff while asking for the same metric. The filing catalog determines eligibility at the effective cutoff, including the filing date itself. The original metric is bound to the user's prior turn and the preceding source, and Data reads the selected version from the fact store. A prior-year fallback remains a partial answer with the requested and delivered years recorded separately. Compound requests continue through the ordinary planner. [Publication lookup](../src/finrag/financial/publication_lookup.py) · [Paired replay](evaluation.md#offline-replay-of-publication-bound-lookups).

State is local to a turn. Clients, catalog objects and shared execution limits live in runtime. The existing conversation coordinator commits the final result and history once. A USD-billion follow-up can bind the previous verified lookup and re-read only its pinned filing for deterministic conversion. Ordinary research retains its model contract. [State and graph](../src/finrag/financial/workflow.py) · [Scope and memory](../src/finrag/agent/conversation.py).

An independent disclosure objective has its issuer, report year and topic determined from the request and eligible filings before Data starts. For example, a request can ask for annual revenue and separately ask what the annual report discloses about an export restriction. The graph fans out to Data and Research, waits for both receipts, and runs Supervisor review and join once. For a result-dependent explanation, the Supervisor first checks the Data receipt. The Research worker validates either instruction against the request and filing catalog. Scoped research uses the existing retrieval and ranking settings and skips the RAG calculation node. Unbound or compound requests retain the existing ordered route. [Explanation contract](../src/finrag/financial/explanation.py) · [Planner and answer input](../src/finrag/agent/nodes.py).

The Supervisor charges the parallel Data read to the parent budget before fan-out. Its isolated connection is read-only and shares the parent deadline and cancellation signal. When an explicit request binds to one offered Data tool, the Supervisor can select it locally. Ambiguous Data choices can call the bounded selector, which can select one offered tool or abstain. That path stays serial under the shared provider control. SQL, source eligibility, formulas, Decimal calculations and display units are handled by code. Each Worker returns to the Supervisor. A local timeout can leave a cited partial answer from the other branch. [Data tool selection](../src/finrag/financial/data_agent.py) · [Offline scheduling](evaluation.md#offline-supervisor-scheduling-comparison).

The Supervisor verifies calculations, eligible sources, citations, company scope and duplicate figures. Quantified attribution in mixed explanations requires a self-contained quotation from an eligible source. An unverified requested attribution remains a delivery gap. For net-income change explanations, the Supervisor can add a missing consolidated operating-income direction from the comparable filing columns after matching the current net income to Data's receipt. Comparative figures and management attribution remain separate. The optional bounded semantic check can resolve model-reported coverage flags, while required attribution gaps and citation-scope conflicts are resolved by the deterministic checks. [Mixed explanation validation](../src/finrag/financial/explanation.py).

When a single annual lookup also asks why that amount changed, Data can include the preceding fiscal year in the same read. It admits the comparison only if both facts use the same published filing and currency and the fiscal periods are consecutive. The response cites the prior comparison column separately from Research's explanation. If the amounts cannot be reconciled, the current amount and supported explanation remain available with the comparison gap shown in the trace. [Data receipts](../src/finrag/financial/tools.py).

Across turns, the session coordinator commits the result once. The next turn receives typed task scope and source references through that coordinator. An inventory calculation accepts either a canonical Data metric or a scoped Research intent, then validates the actual annual dates and units from source. A restated baseline requires the reported segment row and a published source pin. The current topic can change while that baseline remains available. [Accounting follow-ups](../src/finrag/agent/inventory_followup.py) · [Baseline persistence](../src/finrag/agent/comparison_reuse.py).

Context admission can recover one intact source passage when an otherwise direct rerank receipt has an off-by-one line error. The original line selection stays invalid, and the passage still goes through overlap and token checks. Generation verifies adjacent citations before converting explicit USD scales. The Supervisor can add a short annual statement comparison when the cited current value matches the Data receipt and both fiscal periods verify. The audit records each operation separately from the draft and preserves unresolved management explanations. [Context admission](../src/finrag/retrieval/selection.py) · [Money-scale verification](../src/finrag/answering/money_scale.py) · [Explanation join checks](../src/finrag/financial/explanation.py).

When a cross-company plan already has the scoped tasks, a literal request to present their results side by side can share those tasks. The Planner revalidates the amended plan, including issuer and fiscal scope. Research generation checks for recognized aggregate inventory releases in cited passages before reporting product-level attribution. Trace records each accounting-scope correction. Under an explicit batch ceiling, the Supervisor Planner can reserve a smaller provisional answer allowance when the full preferred hold would reject an otherwise affordable call. The actual answer still has to pass admission at its own ceiling. Budget refusal traces include the remaining balance, the attempted call ceiling and the answer hold. [Offline replay](evaluation.md#full-run-regression-analysis-and-offline-replay).

A rejected Supervisor proposal first checks a verified assignment or cached Research plan. If neither exists, `financial_plan_recovery` records one bounded attempt through the ordinary Research planner. The replacement must pass the same issuer, period and source checks before dispatch. The Supervisor recognizes verified comparative amounts already present in the cited explanation before adding an operating-income direction. [Recovery and replay](evaluation.md#bounded-recovery-and-supplemental-cohort).

For a narrow Research follow-up, Supervisor can use prior questions as source provenance without returning their results again. It keeps the filing scope, history links and query text, and records any prior need ID removed from the delivery plan. The plan must still validate, and every original task must cover the current need. Explicit comparisons, saved bases and clarification paths keep their own delivery rules. Research-only generation uses the ordinary RAG prompt. The candidate [renderer](../src/finrag/answering/generation.py) keeps internal headings in the trace and retains a label for fragments or missing period context. It only reorders independent sections when their quoted questions have unique positions. Citations, scope notices, evidence gaps and limitations remain visible. For a validated mixed assignment, [research_input](../src/finrag/agent/nodes.py) gives the context builder and explanation writer only the remaining narrative task and its scope. The Supervisor keeps the original question and Data receipts for delivery and conversation history. [Request isolation checks](evaluation.md#mixed-explanation-request-isolation). A Data proposal whose objective also requires narrative explanation leaves the full Research plan eligible. [Prompt parity checks](evaluation.md#research-prompt-parity).

For mixed answers, the Supervisor checks citation scope before suppressing a repeated Data value. Suppression requires a stand-alone restatement of the dispatched metric and a matching value and unit. A comparative sentence or a cited explanation can remain even if one of its numbers matches the receipt. Independent Research disclosures do not receive a comparative bridge about the Data result. [Mixed ownership replay](evaluation.md#offline-mixed-ownership-regression).

The financial facts version is explicit in the serving profile. The default retains `annual-facts-v2`. Backfill with `financial_facts_version: annual-facts-v3` publishes a separate set that can recover a broader XBRL tag from an eligible gross PP&E purchase row. A scoped FCF alias can bind to the deterministic cash-purchase proxy once the current request supplies that basis. Data renders the sourced operands and a comparable annual cash bridge. Research retains responsibility for relevant filing explanations. [Fact audit and pilot](evaluation.md#cash-purchase-fact-version-and-diagnostic-replay).

The Supervisor can compile narrow registered comparisons from a prior cited scope or a confirmed pending metric. The current cutoff constrains a new fact read. Cross-issuer metric confirmation keeps the original comparison and shows who is higher, both values and each filing's fiscal period. The task is traced under `verified_followup`; unmatched or compound intent follows the existing planner. [Chronological pilot](evaluation.md#matched-chronological-boundary-evaluation).

An explicit return to a previously verified gross cash-purchase proxy can use the saved issuer and formula. Data reruns the calculation under the current cutoff and formats it in the user’s requested unit. A mixed response can commit the verified Data cutoff even when Research is incomplete. The Research response schema allows an empty overall limitations summary while checking section coverage and citations. [Cash-basis dialogue](evaluation.md#cash-basis-restoration-across-three-turns).

For a subsequent comparison with an issuer-reported free cash flow measure, the Research answer node can combine an admitted reconciliation table with a fresh Data receipt. The prior turn binds the formula only. The current filing and receipt provide the reported amount, cash-flow operands, units and citations. Incomplete or conflicting sources keep the ordinary model path. [Saved-trace replay](evaluation.md#replaying-the-false-partial-response).

Generation adds provision and release guidance only when the request or evidence objective concerns that accounting treatment. The source-specific output check is still applied to generated drafts. [Frozen replay and regression coverage](evaluation.md#frozen-63-turn-exact-receipt-replay).

The request control scopes the store’s catalog reuse. Planning, retrieval and citation verification can share one read of the published filing view. A new request, another store or an administrative lookup reads directly. Publication and company metadata writes through the same store clear any cached view. [Measured local catalog overhead](evaluation.md#local-catalog-overhead-on-frozen-replay).

The trusted backfill verifies the source hash and Inline XBRL contexts. Version `annual-facts-v2` also admits comparative annual periods when their consolidated tagged annual contexts form a consecutive chain from the known reporting year. The source pin and disclosure date belong to the filing carrying the comparative value. The read path uses a read-only transaction and parameterized filters on cutoff, issuer, metric, fact FY and explicit report ID. Conflicting eligible amounts and unsupported bases produce explicit gaps. The Data tool uses validated operands and Decimal to return facts and derived results with source anchors. Run the backfill before selecting C on an existing database. [Facts](../src/finrag/financial/facts.py) · [Storage](../src/finrag/financial/store.py).

Start from a published corpus. The backfill and pilot use local data and fixed research receipts. The live conversation command may use providers for research turns.

```bash
python -m finrag.serving.cli financial-backfill
python -m finrag.evaluation financial-workers --config configs/conversation-memory-evaluation.json --output /tmp/financial-workers.json
python -m finrag.serving.cli --config configs/conversation-memory-evaluation.json serve --conversation-live --financial-workflow supervisor --port 8002
```

[Spec and tasks](../specs/017-financial-workers/spec.md) · [Offline comparison](evaluation.md#financial-tool-and-supervisor-pilot).

The optional `pipeline.compact_planner_payload` setting omits JSON Schema titles and uses compact JSON in both single-turn and conversation planning. It preserves request fields, catalog selection, history, schema constraints, and the existing planner repair limit. Its prompt version and cache keys are separate. The default uses the original encoding.

`compact_answer_payload` is an opt-in downstream layout. The answer and worksheet models receive the same answer needs, source text, citation IDs, report metadata and constraints. Retrieval jobs, source URLs and internal chunk offsets remain in serving state and traces. Context selection and worksheet result admission keep the existing envelope. The actual serialized model input is still checked against the configured cap. The generation trace records the layout version.

The optional `verified_segment_change` setting can answer an inherited two-year business amount comparison directly from a complete admitted financial table. The answer node checks the company, dates, measure, business row and source unit, then runs the Decimal worksheet. Unsupported or conflicting evidence uses the ordinary answer path.

The optional `verified_inventory_bridge` setting reconciles a signed inventory write-down table with consolidated gross-profit amounts from the same annual report. It verifies the management discussion and statement scales independently, cites the previously admitted source blocks, and renders the Decimal calculation. A demand attribution follow-up can report the unallocated remainder and cited factors.

With `verified_inventory_days` enabled, the Supervisor can send a single consolidated annual inventory-days task to Data. The typed request carries ticker, consecutive fact years, disclosure cutoff, formula ID and the source turn when scope comes from a verified inventory comparison. Data uses a bounded, parameterized PostgreSQL lookup of published statement blocks. The shared calculator validates dated inventory and cost-of-sales rows, overlapping comparative values and consistent units. It calculates with Decimal and the actual interval between fiscal year ends. The Supervisor checks the returned scope and passes on the source citations and operand audit. An unresolved filing amendment, conflicting restatement, or missing operand leaves the result unverified.

The Research path can apply the same calculation to its admitted evidence. The user's objective and verified scope select the tool. The number of planner evidence needs has no effect on that decision. Data uses code for source validation, formula selection within the tool, and arithmetic. Language models belong at the planning boundary for intent and scope that require interpretation, or in Research for an explanation grounded in filings. With `presentation_reuse` enabled, an immediate annual-only follow-up can reuse the checked citations to explain why the annual figures cannot determine a quarterly turning point.

With `verified_cash_flow_basis` and `presentation_reuse` enabled, a supported cash-flow comparison uses the exact annual cash-flow statement. It reconciles separately reported continuing and discontinued amounts before subtracting cash PPE purchases. An add-row request preserves the prior rows and reports a missing value when the new issuer discloses only combined PPE and intangible purchases. Explicit approval applies to one named row. The branch supports dated columns and calendar-year headers, and falls back for conflicting statements, unverified amendments, or ambiguous consent.

The optional `verified_revenue_growth` setting computes annual revenue growth for a qualified conversation follow-up. Every year-over-year pair comes from one complete admitted table, and overlapping tables must agree on the measure, basis, period ends, amounts, and unit. The answer includes the comparison base. A causal need can be omitted only for a question that asks solely about the trend.

With `presentation_reuse` and `verified_market_share_boundary` enabled, a follow-up about a proposed company-only market-share denominator can reuse the immediately preceding revenue comparison. The coordinator revalidates the source pins, report dates and financial bases before explaining the evidence boundary. It makes no market-wide estimate.

With `presentation_reuse` and `verified_pinned_business_table` enabled, the coordinator can answer a named monetary row lookup from an already cited annual table. A subsequent prior-year or difference question can use the same publication and evidence. The handler verifies the issuer, measure, dated columns, printed unit, and full source span. Temporary lookups keep separately saved comparison definitions.

With `presentation_reuse` and `verified_consolidated_followup` enabled, the coordinator can read a consolidated amount from the same pinned annual publication after an explicit scope switch. A bounded SQL query finds the titled statement if it has yet to be cited. Subsequent amount and scale requests can reuse the verified statement pin. Scale conversion preserves the source currency and remains independent of saved segment comparison bases.

The optional `rerank_verified_partial_reuse` setting revalidates finalized partial receipts for the exact question, needs, source lines, and ordered candidates. A complete cache hit takes precedence. Valid grades must be a majority and directly support all requested needs in the batch. Rejected rows remain quarantined. Partial records use a separate cache directory.

With `presentation_reuse`, `group_scope_planning`, and `verified_temporary_group_reuse` enabled, a named group operating-income follow-up can reuse the original combined segment row and its restatement note. The next same-scope annual comparison can reuse that publication and source row. Both operations leave saved comparison definitions unchanged.

The opt-in `verified_published_segment` route binds a named business to its published segment label and a single annual report. It verifies the annual columns, source units, and matching sales and operating-income rows before calculating changes. A narrower product margin question can reuse the segment table and its definition to explain the disclosure boundary. The opt-in `verified_segment_attribution` route revalidates an immediately preceding margin and makes one bounded read from that filing for the operating-income explanation, revenue explanation, and segment definition. Each disclosure has its own citation. Both routes require `presentation_reuse` and `segment_routing`; unresolved or conflicting source matches use the ordinary planner.

The opt-in `verified_customer_disclosure` route follows one issuer's previously discussed direct customers into one specified annual report. It checks the disclosed count and revenue percentages from text or a dated concentration table. The response cites the purchase-path definitions and explains the limit on identifying end users. Explicit issuer switches, indirect-customer requests, and unverified scopes use ordinary planning. This route requires `presentation_reuse`.

The 2026-11-07 reliability follow-up keeps planner, ANN parameters, fusion, reranker and context caps unchanged. The experimental generation profile emphasizes complete comparisons, late rounding, period-specific accounting-effect bridges and trend checks. Both that profile and arithmetic preparation require `calculation_tool=true`; the default generation prompt is unchanged. Structural repair and optional arithmetic remain within the shared paid-call ledger and 24K input cap. A second invalid structure remains a visible failure; a rejected arithmetic worksheet supplies no verified results. These checks do not establish answer truthfulness.

## Storage and provenance

`documents` holds immutable filing metadata; `blocks` holds parsed text/table structure and DOM/character locators; `chunks` holds source spans, embedding text, vectors and lexical fields. `publications` makes complete documents visible. `postings`, `term_stats` and index length statistics support BM25. Every selected evidence record carries document/accession context, date and source spans.

The current serving namespace is `finrag_live_ready`. The old `finrag` (five research chunk configurations) and `finrag_live` (bootstrap copy) schemas were removed on 2026-11-07. Compact historical results remain under `reports/public/`; retired vectors do not occupy a second database copy. The active schema retains one selected chunk configuration. Current ingestion publishes directly from HTML and metadata; it does not require bootstrap or the old research database.

Company aliases can be updated through the trusted metadata CLI without editing Python issuer lists. They are business entity metadata, not tenant authorization. This service has no public deployment or multi-tenant authorization claim.

## Correctness boundaries

- Report FY and a numeric table's fact FY are different. Explicit report constraints and confirmed scopes are guarded; arbitrary financial-period language still needs clarification and held-out evaluation.
- The FY guard recognizes explicit `FY2024`/ranges and bounded company associations. It is not a universal temporal parser. Unknown aliases should be clarified or registered rather than guessed.
- Long tables with four or fewer rows are retained even after preceding prose. Rows/headers can exceed the target chunk size; source coverage does not prove correct financial column interpretation.
- Citation existence, source offsets and answer shape are checked. Numeric accuracy, causal support and claim-level entailment are not automatically verified.
- A monotonic request deadline, native phase/SQL timeouts and cooperative cancellation are implemented. Already submitted synchronous calls drain; hard real-time interruption and representative load acceptance are not claimed.

The ANN filtering and iterative-scan approach follows [pgvector's documented behavior](https://github.com/pgvector/pgvector#filtering). Small filtered sets may favor exact search; no automatic router is currently enabled.


## LangGraph migration — 2026-11-08

`agent/runner.py` binds RunPolicy, then invokes the compiled graph. `agent/nodes.py` calls the existing algorithms; `reference.py` retains the sequential rollback control. Plans, ranking, evidence and answer inputs are compared with deterministic receipts; this is an orchestration check, not a new answer-quality score. Node transitions/tool receipts and additive typed outcomes are recorded alongside the original spans. No graph retry policy or checkpoint backend is enabled. Availability gating does not assert semantic sufficiency.

`configs/serving.json` keeps the same retrieval/context/model settings and adds `engine` and `run_policy`. Request-local counts and optional deadline/cost caps share the existing persistent ledger; unknown charges remain held. Deadline checks are cooperative, with existing HTTP/SQL timeouts for in-flight operations. [Detailed source and state map](repository-layout.md).


## Shared execution control — 2026-11-09

`serving/runtime.py` starts the request trace/control **before resource setup**, then `agent/runner.py` binds it throughout the graph. `agent/policy.py` owns request-wide node/model/provider/search/repair/recovery counts and monotonic time. `providers/llm.py` owns the sole persistent monetary ledger, including atomic answer headroom and optional resumed batch caps; there is no second balance.

Active policy: 180s/request, $0.15/request, $0.04 answer headroom, ≤16 nodes / 32 logical LLM calls / 64 actual provider requests / 192 search attempts. Planner/answer and each rerank batch get at most one schema repair; the whole request has one confirmed SQL-timeout recovery. Connect-only retry defaults to zero. The active cumulative shared stop is $4.90 of the user-authorized $5 total; $0.10 is retained for legacy embedding usage outside this ledger. Settled charges and unresolved reservations are preserved. This corrects the stale $1.60 default on 2026-11-12; per-request, retrieval/context/model parameters remain unchanged.

HTTP phase and search SQL timeouts are clamped to remaining time. Stream disconnect, explicit local cancellation and CLI Ctrl-C prevent subsequent actions; in-flight operations are not promised to stop instantly. Known late usage settles before delivery is suppressed; unknown charges remain held. Technical failures preserve typed outcomes and may expose **evidence-only** fallback without a generated answer. Scope insufficiency and dependency failures remain distinct. See [policy behavior and offline verification](rag-agent-refactor.md#6-orchestrator与执行策略).

## Live workflow observations — 2026-11-12

The browser reads graph-owned topology and separate node/stage events. New executions capture bounded allowlisted business state and operation-linked spans; old state omissions stay explicit. Managed local evaluation history enables baseline replay with no provider calls. This is additive observation/UI work: query planning, retrieval, reranking, generation and budgets are unchanged. [UI and module guide](trace-explorer.md).

## Analysis periods and information cutoff — 2026-11-12

`Request.as_of` limits filing availability (`filed_at <= as_of`); it does not choose the requested fact year. The browser defaults it to today under Advanced options. Explicit requested/confirmed periods survive planning; eligible later filings may support earlier facts when the user has not restricted report years.

`agent/planner.py` adds `Plan.temporal_scope`: analysis-period interpretation, scope source, exact user quote when applicable and a concise decision basis. New live responses require it; old records remain readable. Planner cache identity is `catalog-queryplan-v4-temporal-scope`. With no period and a reasonably answerable question, use each requested company's eligible catalog report years and disclose that metadata in the rendered answer. Reject omitted default coverage, fabricated scope quotes or a clarification scope routed to retrieval. Material calendar/fiscal or comparison-period ambiguity asks a concrete question and follows the existing early clarification exit. Semantic ambiguity judgments remain model-dependent and need subsequent authorized real-query evaluation.

`core/observations.py` and `serving/explorer.py` allowlist the annotation; `static/js/inspector.js` displays recorded scope plus its provenance. `answering/generation.py` prepends a deterministic metadata notice for catalog-default scope even when the model omits it. No Top-k, index, reranking strategy, answer model, budget or retry settings changed for this increment. Offline tests: `tests/test_temporal_scope.py`; spec: [temporal scope](../specs/015-temporal-scope/spec.md).

## Conversational foundation — 2026-11-16

[Spec 016](../specs/016-conversational-rag/spec.md) defines the local conversation entry. Admission in `serving/conversations.py` precedes the compact `prepare → execute_turn` graph. The live service loads at most two committed user turns and current session state before invoking the shared research graph. The repository owns the terminal commit.

PostgreSQL uses `finrag_conversations_live` for live turns and `finrag_conversations` for mock turns. Each schema contains `conversations`, `conversation_turns`, `conversation_evidence` and checkpointer-owned tables. Conversation revision/owner, original input, scope patches/provenance, result, queries, policy identities and evidence references are durable. Checkpoints contain only server IDs/revision/progress, never candidates, clients or large context. Application records own recovery: no `invoke(None)`/paid-node replay. Pending execution returns its original running receipt; explicit operator interruption fences late completion. Unknown billing requires reconciliation and preserves the original ledger hold. Each accepted new turn receives a fresh RunControl/deadline under existing caps. Mock mode prohibits provider calls. Explicit `--conversation-live` enables providers with the existing shared ledger and per-turn caps.

The local CLI server uses [shared admission](../src/finrag/serving/admission.py) for HTTP queries and conversation streams on one host. A request must acquire both a process slot and a file lease before submitting work. The host lock is scoped to one local directory, just like the budget ledger. A short retry applies only to contention while updating the slot registry. A full pool returns 429 immediately. The same-host limit does not include direct CLI queries or evaluation jobs.

The server derives separate cancellation keys for single queries and conversations. Cancelling a turn first checks ownership and running status in PostgreSQL. A different worker can signal the same request using its owner, conversation and idempotency key. Workers check the signal at existing cancellation boundaries. The files contain fixed-size hashes and control bytes.

The conversation stream reserves a slot before database admission. One tracked worker opens the repository, commits admission, executes the turn and releases the slot. The HTTP handler waits for the admission result before returning an event stream. Conflicts and capacity limits return HTTP 409 and 429. If the handler is cancelled during admission, only its own new turn receives a cancellation signal. Shutdown also signals workers that have not returned a turn ID yet. Neither path releases the slot until the worker drains. An unknown commit or process crash still requires operator reconciliation. See [local verification](development.md#conversation-recovery-checks).

Setup/inspection is explicit through `conversation-db`; startup performs no DDL. The checkpointer uses a dedicated connection, isolated search path and a restricted serializer. Contracts include pending clarification and versioned memory/resolution/retrieval ports. Clarification lifecycle, source validity, bounded gap/citation ports and local conversation endpoints/UI are now implemented for offline fixtures. Actual semantic compression and routing/relevance/reuse policy selection remain strategy work; no model/threshold/TopK winner is claimed. [Entry commands and offline checks](../README.md#conversation-foundation-f0f7).

### Offline conversation entry (F4–F6)

`serve --conversation-mock` registers `serving/conversation_api.py` and serves `static/conversation.html`; `/query` and `/query/stream` are blocked in that server. Default `serve` and single-turn strategies are unchanged. Each browser has an opaque HttpOnly/SameSite owner cookie; every history/turn/trace/cancel read checks repository ownership. POST admission precedes SSE/worker dispatch. Same key/payload reuses the receipt, active conflicting turns/revisions return 409; disconnect requests cancellation while admission remains held until worker drain. Reload/replay are GETs only. Trace observations are copied before enqueue and saved privately after terminal commit; missing trace does not rerun work.

Cancellation and interruption consume a revision for audit and idempotency. They preserve the last committed scope and the pending clarification, including its original ID and an updated revision. Cancelled turns remain in the audit history and are excluded before selecting recent or older context.

Pending clarification ID/revision is checked on admission. Confirmations start fresh turns; explicit set/clear scope patches survive JSON roundtrip without losing unset/null semantics. Replacement, correction and topic switch retain append-only history. Reused references must originate in the same conversation, then pass current source identity/hash/publication/span/cutoff/scope and separately injected relevance checks. Block-relative offsets and quote hashes are required. `conversation_evidence.py` compiles bounded gap jobs, deduplicates under one context cap and assigns turn-local citation IDs. The mock path uses synthetic source lookups; it does not call pgvector, embeddings or a reranker and does not report those as real SQL/model attempts. The published LiveStore source reader is a separately tested read-only adapter, not an enabled conversational policy.

The UI shows recorded state fields rather than reconstructing unavailable snapshots, actual stage timing/source hashes and explicit skipped retrieval. Fixture routing/formatting/answers demonstrate plumbing only. No production memory strategy, context-compression policy or model was selected.

### Offline conversation evaluation (F7, 2026-11-18)

`python -m finrag.evaluation conversations` runs typed synthetic stimuli through the existing ConversationCoordinator on disposable PostgreSQL. `evaluation/conversation_fixtures.py` supplies current-turn environment/summary/cache receipts; `evaluation/conversations.py` executes chronology, checks behavior after execution and writes reports. Future inputs/expected labels never enter ports; failed predecessors are retained as actually recorded. An outer provider guard also covers port construction/configuration; per-turn controls remain independent. Default serving/retrieval/generation are unchanged.

Reports keep every planned turn/conversation, distinguish expected fault behavior from technical delivery, and link recorded failure traces without replay. Private turns/traces stay in ignored reports/current; a fixed allowlist produces the public aggregate receipt. Missing observations do not imply zero spend; unknown holds/nonzero provider use reject an offline capability run. Simulated estimates and synthetic cached-grade values are not measured savings. These hooks do not select memory compression, rewriting, semantic relevance or a model. [Evaluation contract](evaluation.md#conversation-foundation-contracts-f7).

### Scoped conversational planner

The optional [conversation adapter](../src/finrag/agent/conversation_planning.py) sends the raw question, the latest resolved focus, two prior user turns and any eligible comparison separately. A saved comparison is supplied only when the current turn refers to the earlier agreement. Prior assistant text is excluded from the planning context. Selected history provides provenance without adding mandatory issuers, exclusions or report years.

In this mode a single call returns `intent`, `retained_result_ids` and the existing research plan. LangGraph executes the research plan. Retained results are pre-authorized presentation handles and do not add search jobs. Each handle is checked against the active filing catalog and cutoff. The caller owns evidence validation and display assembly. The resolved intent is available to generation and the next conversation turn; use current verified evidence to support financial claims. Missing saved comparisons route to clarification without retrieval.

The bounded validation repair is shared with single-turn planning. Conversation responses use a distinct prompt version/cache identity. The single-turn schema and default web API, the offline conversation UI, retrieval defaults and policy limits are preserved. The adapter's comparison reference detection covers explicit common phrasings. Broader natural-language coverage and mixed questions that combine an unresolved comparison with independent answerable tasks remain evaluation targets.

The research runner resolves explicit disclosure dates and supported relative day shifts before observing the catalog. A natural-language adjustment applies to the current turn. Conflicting or unresolved adjustments ask for a precise date. The planner rebinds a misattributed quote only when it matches a selected eligible history source. An omitted issuer can be inherited from a single validated recent focus. A question solely about a uniquely identified filing's availability compares its filing date with the effective cutoff using catalog metadata. It makes no model or retrieval call. Known missing comparison anchors return targeted clarification. A model clarification can be delivered without a fiscal-period assertion when its only validation error is a peripheral temporal annotation.

Issuer binding checks both alias identity and provenance. For a history-linked follow-up that omits the issuer, the planner can add the validated recent focus turn when it supports the selected issuer and the selected history cannot support the mention. The final plan still passes the current scope, exclusion, report-year and cutoff validators.

The shared LLM reranker records isolated row failures under `rerank.outputs.event[].candidate_issues`. Only validated grades can reach context selection. Duplicate IDs invalidate their candidate, and missing, unbound and invalid grades are logged. An empty validated context follows the graph's insufficient-evidence route. Batch envelopes that cannot be parsed and truncated outputs use the bounded repair path. Only complete validated batches enter the reusable cache.

The opt-in `rerank_budget_fallback` profile stops new rerank requests after a pre-submission monetary refusal. Validated grades and complete cache hits keep their priority. Candidates in batches that could not be purchased may enter context in their original fused order, within the same cutoff and context limits. The trace identifies these ungraded candidates separately. Answer generation still uses the same reservation and releases the answer headroom through the ordinary ledger path.

`rerank_compact_response` bounds first-attempt output by batch size and retains score, need IDs, and one-based source ranges. `rerank_compact_lines` additionally encodes the same source lines as an ordered string array. The protocols preserve batch boundaries and have distinct cache keys. Validated older cache entries remain reusable. The trace records the protocol and the actual response budget. The existing full-cap repair remains available for a truncated or invalid batch envelope.

Scoped factual follow-ups with a cited recent subject, a single issuer and overlapping fiscal periods can use the existing bounded planner repair to check an independently answerable part. Scope changes or invalid replacements preserve the first valid clarification. Formatting requests that prohibit new facts require verified prior rows. These checks do not extend the recent-history window.

With `presentation_reuse` enabled, a successfully delivered research answer can save a small presentation snapshot in turn JSON. For a supported format-only request, the conversation adapter checks the immediately preceding result, cutoff, issuer scope, filing hash, index publication signature, and source offsets. It either renders prior statements directly or spends one short model call to select statement IDs. The model cannot author rows or citations. The trace records the source turn and the new citation mapping. The formatting request stays visible in recent user history. Research focus and previously consulted reports come from the most recent substantive turn in the same two-turn window. Formatting snapshots do not extend that window. Missing or stale snapshots return a clarification. The live benchmark can exercise this profile through its `--config` option.

`group_scope_planning` covers explicit aggregate follow-ups over business names previously stated by the user. It requires one prior delivered issuer and fact year. The same-scope prior-year follow-up uses the focal annual report's comparative column, subject to the ordinary filing and cutoff checks. This route builds the existing QueryPlan without a model call. It leaves company-wide totals and ambiguous profit definitions to the ordinary planner.

With the segment catalog enabled, a delivered two-year revenue comparison can anchor a short margin follow-up to the same business and periods. If retrieved source context includes a complete fiscal table with the named segment's net sales and operating income, the answer node verifies the source spans and uses the Decimal calculator. One computed change drives both the stated direction and the displayed rates. Missing or conflicting evidence keeps the ordinary answering route.

When `segment_routing` and `presentation_reuse` are enabled together, the conversation adapter can also reuse a prior delivered segment revenue and operating-income answer for a plain year-over-year margin question. It revalidates the report publication, span, and cutoff. A unique table with both periods and both segment metrics supports a Decimal calculation before new research. The trace records the preceding turn, citation, and expressions under `segment_margin_reuse`. Requests with a new scope, an excluded or ambiguous segment, or an incomplete comparative table continue through normal planning.

The opt-in source reuse path can also read a requested consolidated monetary line from an already cited annual income statement. It requires a single unchanged issuer and FY, the source-adjacent consolidated statement title, the exact published period end, a unique row, and the stated scale and currency notation. This lookup retains a separate saved comparison definition. `consolidated_statement_reuse` exposes the source turn, fiscal scope, and line in the explorer.

With `group_scope_planning` and `presentation_reuse` enabled, an explicit restated baseline can be verified against a previously cited named segment row and its matching restatement note. The saved definition carries the issuer, metric, business group, comparative fiscal year and a server-owned source pin. The pin contains identities and offsets. A later explicit return to the saved group revalidates that pin and reads both annual amounts from the original table. The general recent-history window stays at two turns. `restated_comparison_reuse` records the scope, source turn and verified row. A changed count, different issuer or year, unavailable publication, or conflicting profit basis follows ordinary research or clarification.

With `presentation_reuse` enabled, `filing_period_metadata` handles an isolated fiscal period-end question when the known published reports agree on one issuer, report fiscal year, and end date. It filters publication eligibility by the disclosure cutoff and can attach a revalidated prior citation. The resulting turn records the actual report identity separately from any saved comparison baseline. Ambiguous dates, report selection, or compound requests follow ordinary research.

Explicit natural-language comparison setup with a unique fiscal year and presentation can produce a validated comparison definition. `comparison_memory.py` checks the requested subject, metric and candidate filing vintage. The conversation repository and chronological benchmark commit that definition with its originating turn after successful delivery. A subsequent comparison re-reads the source financial inputs under the active cutoff. The state holds the definition without the financial values.

### Memory, Supervisor and answer contracts

| Boundary | Model output | Application checks |
| --- | --- | --- |
| Conversation | Ordered `intent.business_members` for two to four business lines of one issuer. Use `business_scope` for a single scope. | Bind the names to the user’s words, derive the display label, and persist the members with the confirmed comparison. On recall, check the confirmation ID, issuer, scope and source pin. Read old labels only with supporting context. |
| Supervisor | One source span per need, tool, targets, operation and assigned need IDs. | Resolve the metric against those spans or eligible history. Reject mismatched periods, units or reversed annual changes. Keep peer order. Bind lookups to per-need companies when tasks specify ownership. The session sets the publication cutoff. |
| Writer | Inline evidence IDs in each section. | Derive the ordered citation list. Validate references against the evidence set and the issuers assigned to the need. Reject extra legacy references. Recheck after editing the answer. |

These checks establish provenance and structural consistency. They cannot establish that a cited passage entails a causal claim or identifies the first quarter in a trend. See [offline regression limits](evaluation.md#paired-contract-replay).

The graph applies a narrow standalone scope check before catalog SQL, then reads the published issuer aliases, fiscal periods and disclosure dates needed by the planner. This grounds company and period selection and costs a metadata read for ordinary requests. Mixed and ambiguous requests continue to scoped planning. `PLANNER_PROMPT` defines the SEC research role and scope rules. `ANSWER_PROMPT` requires source evidence and validated citations.

`segment_routing` is an opt-in catalog setting. Ingestion derives distinct branded labels and acronyms from visible rows linked to iXBRL business-segment facts. PostgreSQL stores them in the published document's company metadata. Only uniquely attributable names with a filing available by the request cutoff can validate issuer provenance. The planner receives matching labels and source document IDs when the question or relevant history names those labels. The retrieval plan still carries the requested business and fiscal scope. Generic labels such as “International” continue to need an issuer. Backfill existing publications with `python -m finrag.serving.cli segment-metadata --document-id DOCUMENT_ID --html PATH`. The command validates the raw file's published checksum and updates metadata without embedding or replacing the index.


## Conversation scope follow-up — 2026-11-29

The conversation-only planner prompt has its own cache identity, `conversation-plan-v5-scope`. It separates company-level and segment-level totals, keeps the prior quantity's scope for presentation-only changes, and allows eligible comparative columns for earlier fact years. A scope-consistent initial clarification may enter the existing one-repair path if its provenance is an older visible user turn. The single-turn schema, model, top-k, candidate and context limits stay the same. [Live evaluation and remaining scope errors](conversation-results.zh-CN.md).

### Offline scope and assignment experiment

The [staged planner](../src/finrag/financial/staged.py) accepts fixed replies in a separate
LangGraph entry. It does not run in the API or commit conversation state. A stage boundary
defines ownership of a decision. The number of inference calls remains an experimental choice.

| Stage | Owns | Reuses |
| --- | --- | --- |
| Understand | Current company mention or history reference, filing FY, fact FY, optional disclosure cutoff, user requests and an optional baseline instruction | Current user text and the verified conversation projection |
| Resolve scope | Bind a unique issuer and annual filing, enforce session limits and distinguish report year from comparative columns | Catalog, confirmed scope and verified history |
| Assign | Select registered operations, display units, a disclosure query and any dependence on a higher or lower amount | Typed tool calls, delivery contracts, evidence plan and validator |
| Execute | Schedule independent work or filter the follow-up by a verified comparison | The existing Supervisor worker graph, decimal tools and Research |
| Check delivery | Verify the ranked issuer and filing against the actual evidence. Keep verified amounts if the explanation fails. Emit an eligible baseline only after complete delivery | Existing source checks and finalization |

Scope and assignment are separate typed replies. No model supplies document IDs, task identifiers,
SQL, or a preselected winner. Run the [offline checks](../tests/test_staged_supervisor.py) with
`python -m pytest -q tests/test_staged_supervisor.py`. They include synthetic issuer labels, swapped
operands, negative amounts, equal values, missing facts, date conflicts and history isolation.

This experiment targets original annual filings, one calculation over bounded inputs and at most
one explanation objective. A conditional explanation can select between two same-period filed
amounts. Multiple unrelated research scopes, amendment selection, unresolved dates and ambiguous
history stop before execution. Language recognition, model stability, task completeness and
end-to-end cost require a separate paired evaluation. Keep the default plan and cache path as controls.

#### Planning-only evaluation

The opt-in [plan_structured](../src/finrag/financial/planning.py) calls the metered model once.
The response contains two typed objects. Scope identifies the issuer or verified history turn,
report year, fact year, literal requirements, exclusions and any explicit cutoff. Tasks describe
the calculation and the disclosure query, including whether Research must wait for Data to select
a peer. The split-call variant remains an offline control.

```text
Request + verified history → one strict proposal → clarification or source binding
  → compile Data operands, filing pins and Research dependency → stop before dispatch
```

[Source binding](../src/finrag/financial/staged.py) rejects ambiguous history and conflicts
with a locked source. A prior-year operation can use the previous column of the same report.
For ordinary subtraction a missing second input must be the only other explicit fact year
in the quoted amount request. The first operand stays first. A clarification authorizes
neither a task nor a memory change.

[Evaluation](../src/finrag/evaluation/planning.py) checks reference labels after inference,
including the compiled Data payload. Repeats compare execution semantics separately from search wording.
This gate covers one calculation and one explanation objective at most. It does not test actual
retrieval, stored conversation recovery or final answers. Run the [offline tests](../tests/test_planning_only.py)
with `python -m pytest -q tests/test_planning_only.py tests/test_staged_supervisor.py`.
The planning-only evaluation does not invoke the server.

### Opening with live workers

The supervised conversation factory accepts `strict_opening=True` for controlled evaluation.
It defaults to false. Only sequence 1 uses [the staged Supervisor](../src/finrag/financial/staged.py).
The same graph node records understanding, scope binding and assignment separately. It makes one
structured model call under the existing budget. Invalid proposals stop before dispatch. Bound
Research plans bypass legacy history selection. Follow-ups use the standard Supervisor with the
conversation state committed by the preceding turns.

The [worker graph](../src/finrag/financial/workflow.py) reuses the same Data tools and retrieval
settings. For signed differences the compiler preserves requested operand order through calculation
and receipt verification. For a ranked comparison, Data verifies the amounts first. The Supervisor
then limits Research to the selected filing and the Supervisor checks the returned evidence against it.
Independent tasks can run concurrently. Only an explicit, successfully delivered single baseline
can become a saved comparison. For tests run `python -m pytest -q tests/test_staged_supervisor.py`.

### Bounded short conversations

The supervised factory also accepts `short_policy="bounded"` for controlled evaluations.
[Short-dialogue planning](../src/finrag/financial/short_dialogue.py) uses two recent user turns
and verified references to an older comparison or baseline. Each turn has one planning call
and at most one additional Supervisor review. This limit excludes worker calls.

The Supervisor binds the current request to a filing before dispatch. A normalized issuer ID
must map to a literal, unique catalog mention or a verified history reference. Data evaluates
each registered metric, including its formula. A reduction operates on the resulting values.
A missing operand never authorizes a guessed comparison. A bounded confirmation may select
a single derived value without changing its metric, unit, company or period.

If the original proposal includes independent Research and only the calculation is invalid,
the [compiler](../src/finrag/financial/staged.py) can still dispatch the checked disclosure
for a single target. The trace records the numeric failure under `data_gap`. The Supervisor checks
citations and emits a partial answer without saving a baseline. A failed source binding,
unverified period or dependent selection cannot take this path. Quoted passages must match
one contiguous span in the cited paragraph before splitting into individually checked claims.
The bounded planner uses the same retrieval limits as standalone Research.

In the bounded experiment, the [assignment compiler](../src/finrag/financial/staged.py)
maps a two-rate subtraction with a point unit to the typed percentage-point operator.
Trace retains both the proposal and the executed assignment. Original-only requests
reject incompatible SEC forms before dispatch. [History binding](../src/finrag/financial/short_dialogue.py)
can resolve a repeated, explicitly named edition if the exact proposed ticker, active
focus and verified recent issuers agree. The selected history ID must still pass the
regular scope checks. The retrieval objective stays in Trace for single checked
disclosures, while the rendered answer retains citations and limitations.

### Experimental single-filing writer

With `ServingConfig.claim_delivery` enabled, a checked request for one filing and
one need can use the [claim writer](../src/finrag/answering/claims.py). The default
remains off. The answer node verifies the source edition, issuer, year, URL and
publication cutoff before generation. Timing and inline calculation tasks keep
their usual writers.

Each statement carries its own evidence IDs and literal excerpts. The compiler
checks those excerpts against the retrieved passages, renders inline citations
and derives section status. A malformed reply can use the existing bounded
repair. For mixed requests, the Supervisor checks which bound statements survived its
filters. Losing a statement or replacing it with a duplicate leaves a gap.
A literal match cannot prove the interpretation of a passage or detect an
omission in the model's initial draft. Evaluate those separately against
independent requirements.

For this writer, a declared evidence gap or lost statement stays open during
Supervisor review. The Supervisor keeps verified financial figures and any supported
explanation. The final note distinguishes partial evidence, a filtered claim
and an unverified quantitative attribution. An independent explanation can
also carry its own note when the calculation fails.

### Evidence-only Research worker

Run `fr-rag-serve serve` for D or `fr-rag-serve serve --financial-workflow direct` for B. Both use the same history window, supervisor plan, financial tools, retrieval, reranker and provider limits. Sending a live question may incur charges.

Research stops at the evidence gate and returns a turn-local [EvidenceReceipt](../src/finrag/agent/conversation.py) with the authorized plan, request context and ordered passages. The receipt records availability only. The Supervisor checks the selected disclosure and consumes the receipt once. For standalone disclosures it invokes the existing answer and validation functions. For eligible mixed requests it sends the bounded history, checked Data results and original passages to the [evidence writer](../src/finrag/financial/synthesis.py). No Research draft is generated. Data amounts remain deterministic. A model response must bind each claim to a continuous excerpt and respect the selected period.

The mixed path permits one contract repair if the run budget allows it. An invalid or unavailable explanation leaves verified numbers intact and marks the answer partial. Unchecked worker text is never substituted. The mixed writer currently supports one explanation objective in one verified filing. A pure numerical lookup does not need a prose writer.

After a fixed-input replay on 12 mixed questions, both modes ran [57 live turns each](evaluation.md). The switch saves a draft on mixed questions. Relevance and delivery coverage still need monitoring.

#### Claim validation in D

The [claim compiler](../src/finrag/answering/claims.py) validates the response envelope, sentence boundaries and every source excerpt. The [evidence-only checks](../src/finrag/financial/claim_validation.py) can omit a complete comparison of two annual rates already delivered by Data. Both periods, issuer, metric, direction and filing precision must agree. Unknown wording, conditions or extra clauses prevent automatic omission. A unique, sentence-initial attribution excerpt may be expanded to the exact source sentence, retaining a comparator within the verified periods. The final citation and attribution checks still apply.

Inspect `supervisor_evidence_write.outputs.claim_checks` by attempt and claim index, then `verify_selection` and `financial_join` for actual delivery. A valid sibling can still be withheld when another claim could contain a necessary qualification. Only the accepted attempt supplies text. Source matches establish provenance. Semantic support, omitted details and relevance still require review.
